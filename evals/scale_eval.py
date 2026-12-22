"""Scale evaluation: do LLM usage and server time stay flat as the graph grows?

Not a test (network, a real model). One persona chats through `POST
/v1/message`, the same route the bot uses, and grows a graph of a few hundred
people, orgs and places. Every `--every` notes the script runs a fixed probe
set. After the live chat it restores the persona's own export padded with
synthetic people (`--pad 1000 3000 10000` entities, ~8 facts each) and runs
the same probes again, so the probes still ask about the persona's real
people, now among thousands.

The probes are a note, a person question, a connection question, an org
question, a date-window question, small talk, a correction and the reads
(/brief, /facts card, /entities overdue, /due-briefings).

Measured per probe:
  * every model call: its purpose (the relation_os function that made it),
    prompt/completion tokens as the provider reports them, and seconds;
  * the request's wall time minus its model time = the server's own time
    (SQL, ER, ranking, rendering), the part that would grow with the graph.

Usage:
    python evals/scale_eval.py --config config.yaml --notes 120 --every 20 \
        --pad 1000 3000 10000 --out scale.json

The embedder is forced to `hash` (local): the subject is the LLM, and a
re-embed of 80k padded facts through a provider would only measure quota.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import sqlite3
import statistics
import sys
import tempfile
import time

import yaml
from fastapi.testclient import TestClient
from zoneinfo import ZoneInfo

from relation_os import config as cfg_mod
from relation_os import llm
from relation_os.server import create_app

TOKEN = "scale-" + "x" * 26
UID = 501
TZ = "Asia/Kolkata"

# ------------------------------------------------------------ model meter
CALLS: list[dict] = []
_real_post = llm.post


def _purpose() -> str:
    """The relation_os function that asked the model (first frame outside llm.py)."""
    f = sys._getframe(2)
    while f:
        fn = f.f_code.co_filename
        if "relation_os" in fn and not fn.endswith("llm.py"):
            return f"{os.path.basename(fn)[:-3]}.{f.f_code.co_qualname}"
        f = f.f_back
    return "?"


def _metered_post(url, body, headers):
    purpose = _purpose()
    t0 = time.time()
    rec = {"purpose": purpose, "prompt_chars": len(body), "in": None,
           "out": None, "error": None, "began": t0}
    try:
        data = _real_post(url, body, headers)
    except llm.ProviderError as e:   # its seconds are model time, not server time
        rec["error"] = type(e).__name__
        raise
    finally:
        rec["secs"] = time.time() - t0
        CALLS.append(rec)
    usage = data.get("usage") or {}
    rec["in"] = usage.get("prompt_tokens", usage.get("input_tokens"))
    rec["out"] = usage.get("completion_tokens", usage.get("output_tokens"))
    return data


llm.post = _metered_post

def _busy(calls: list[dict], spans: list[tuple[float, float]]) -> float:
    """Seconds of the request's own `spans` in which a model call was running.
    Calls overlap (the server starts the likely next one while the message is
    classified), so their durations do not add up."""
    total = 0.0
    for lo, hi in spans:
        at = lo
        for a, b in sorted((c["began"], c["began"] + c["secs"]) for c in calls):
            a, b = max(a, at), min(b, hi)
            if b > a:
                total, at = total + b - a, b
    return total


# --stub: the provider answers with the ground truth the harness set for the
# message in flight. Prompts are still built by the real code, so their size
# is real; tokens are estimated as chars / CHARS_PER_TOKEN.
CHARS_PER_TOKEN = 4
STUB = {"kind": "note", "ext": {}, "list": None}


def _stub_post(url, body, headers):
    prompt = json.loads(body)["messages"][0]["content"]
    p = _purpose()
    if p.startswith("intent."):
        out = json.dumps({"kind": STUB["kind"], "person": None,
                          "list": STUB["list"]})
    elif p.startswith("llm_extract."):
        out = json.dumps(STUB["ext"])
    elif p.startswith("correct."):
        out = json.dumps({"retract_fact_ids": [], "wrong_person": None})
    else:                                    # synthesis, small talk, opener
        out = "Here is what I remember."
    return {"choices": [{"message": {"content": out}}],
            "usage": {"prompt_tokens": len(prompt) // CHARS_PER_TOKEN,
                      "completion_tokens": len(out) // CHARS_PER_TOKEN}}


# ------------------------------------------------------------ the persona's life
FIRST = """Arjun Neha Vikram Priya Rahul Ananya Karthik Divya Sahal Meera Rohan
Kavya Aditya Sneha Nikhil Pooja Varun Shreya Amit Lakshmi Faisal Zara Joseph
Anjali Siddharth Nisha Harish Deepa Manoj Ritu Gautam Isha Pranav Tanvi Imran
Fatima Suresh Leela Kiran Maya Rakesh Swati Ajay Asha Vivek Bhavna Naveen Hema
Tariq Sana Daniel Sarah Michael Emma Lucas Olivia Mateo Sofia Kenji Yuki Chen
Mei Omar Layla Ivan Elena Tom Grace Leo Chloe Ravi Uma Dev Gita Arun Rekha Jay
Pallavi Sameer Ayesha Kunal Radhika Manish Jyoti Abhishek Shalini Vinod Kriti
Dinesh Preeti Sanjay Aarti Hari Neela Babu Malini Akhil Revathi""".split()
LAST = """Menon Kapoor Nair Sharma Iyer Rao Pillai Gupta Reddy Das Thomas Khan
Joseph Varghese Bose Mehta Shah Patel Kurian Chatterjee Singh Verma Mathew
Krishnan George Banerjee Hegde Kamath Shetty Desai Silva Tanaka Wang Hassan
Petrov Brown Garcia Rossi Muller Kim""".split()
ORGS = """Zoho Infosys Bloomline Voicestack Freshworks Razorpay Swiggy Zerodha
Flipkart Byju's Ola Postman Cred Dunzo Meesho Groww Unacademy Nykaa Zomato
Paytm Sarvam Juspay Chargebee Browserstack Haptik Druva Atlan Hasura Setu
Khatabook""".split()
PLACES = """Kakkanad Kochi Trivandrum Technopark Indiranagar Bengaluru Koramangala
Whitefield Bandra Mumbai Powai Pune Hyderabad Gachibowli Chennai Adyar Delhi
Gurgaon Noida Mysore Calicut Thrissur Goa Jaipur Ahmedabad Kolkata Dubai
Singapore London Berlin""".split()
ROLES = ["product lead", "designer", "data scientist", "founder", "recruiter",
         "engineering manager", "sales head", "doctor", "teacher", "lawyer"]
TOPICS = ["the offsite", "a hiring plan", "a trek", "the wedding", "a podcast",
          "fundraising", "a book club", "the marathon", "a side project",
          "moving houses"]
EVENTS = ["a product meetup", "Sana's wedding", "a hackathon", "a school reunion",
          "a conference", "a birthday party"]
MONTHS = ["January", "February", "March", "April", "May", "June", "July",
          "August", "September", "October", "November", "December"]

# The anchors: said first, asked about in every probe set.
ANCHOR_NOTES = [
    ("My close friend Arjun Menon works at Zoho as a product lead; he lives in "
     "Kakkanad, which is in Kochi.",
     {"entities": [{"mention": "Arjun Menon", "kind": "person"},
                   {"mention": "Zoho", "kind": "org"},
                   {"mention": "Kakkanad", "kind": "place"},
                   {"mention": "Kochi", "kind": "place"}],
      "facts": [{"person": "Arjun Menon", "text": "product lead at Zoho",
                 "category": "wrk"}],
      "edges": [{"a": "Arjun Menon", "relation": "friend", "b": "me"},
                {"a": "Arjun Menon", "relation": "works_at", "b": "Zoho"},
                {"a": "Arjun Menon", "relation": "located_in", "b": "Kakkanad"},
                {"a": "Kakkanad", "relation": "located_in", "b": "Kochi"}]}),
    ("Arjun Menon introduced me to Neha Kapoor, who runs Bloomline.",
     {"entities": [{"mention": "Arjun Menon", "kind": "person"},
                   {"mention": "Neha Kapoor", "kind": "person"},
                   {"mention": "Bloomline", "kind": "org"}],
      "facts": [{"person": "Neha Kapoor", "text": "runs Bloomline",
                 "category": "wrk"}],
      "edges": [{"a": "Arjun Menon", "relation": "knows", "b": "Neha Kapoor"},
                {"a": "Neha Kapoor", "relation": "leads", "b": "Bloomline"}]}),
    ("Neha Kapoor's husband Vikram Rao is a doctor at Aster Medcity in Kochi.",
     {"entities": [{"mention": "Neha Kapoor", "kind": "person"},
                   {"mention": "Vikram Rao", "kind": "person"},
                   {"mention": "Aster Medcity", "kind": "org"},
                   {"mention": "Kochi", "kind": "place"}],
      "facts": [{"person": "Vikram Rao", "text": "doctor at Aster Medcity",
                 "category": "wrk"}],
      "edges": [{"a": "Vikram Rao", "relation": "spouse", "b": "Neha Kapoor"},
                {"a": "Vikram Rao", "relation": "works_at", "b": "Aster Medcity"},
                {"a": "Aster Medcity", "relation": "located_in", "b": "Kochi"}]}),
]


def _ent(name, kind="person"):
    return {"mention": name, "kind": kind, "aliases": [], "new": False}


def _fact(person, text, cat, *, date=None, rec=None, parts=(), interaction=None):
    return {"person": person, "text": text, "category": cat, "event_date": date,
            "event_time": None, "recurrence": rec, "relation": None,
            "participants": [{"person": q, "role": None} for q in parts],
            "interaction": interaction}


def _ext(entities, facts=(), edges=(), loops=()):
    return {"entities": entities, "facts": list(facts),
            "edges": [{"a": a, "relation": r, "b": b, "attrs": None}
                      for a, r, b in edges],
            "open_loops": list(loops), "contacts": [], "gifts": []}


class Life:
    """A seeded stream of natural notes: new people early, known ones later.
    Each note comes with the extraction a correct model would return — the
    `--stub` provider answers with it, so a stub run still drives the whole
    write path (intent, normalize_extraction, ER, asks, ingest)."""

    def __init__(self, seed: int, today: dt.date):
        self.rng = random.Random(seed)
        self.today = today
        self.people: list[str] = ["Arjun Menon", "Neha Kapoor", "Vikram Rao"]
        self.used: set[str] = set(self.people)

    def _new(self) -> str:
        for _ in range(500):
            n = f"{self.rng.choice(FIRST)} {self.rng.choice(LAST)}"
            if n not in self.used:
                self.used.add(n)
                self.people.append(n)
                return n
        raise RuntimeError("name pool exhausted")

    def _someone(self) -> str:
        r = self.rng
        return self._new() if r.random() < 0.6 or len(self.people) < 8 \
            else r.choice(self.people)

    def note(self) -> tuple[str, dict]:
        r = self.rng
        p, q = self._someone(), self._someone()
        while q == p:
            q = self._someone()
        org, org2 = r.sample(ORGS, 2)
        place, place2 = r.sample(PLACES, 2)
        role, topic, event = r.choice(ROLES), r.choice(TOPICS), r.choice(EVENTS)
        month = r.randint(1, 12)
        today = self.today.isoformat()
        yday = (self.today - dt.timedelta(days=1)).isoformat()
        P, Q, O, O2 = _ent(p), _ent(q), _ent(org, "org"), _ent(org2, "org")
        L, L2 = _ent(place, "place"), _ent(place2, "place")
        k = r.randrange(10)
        if k == 0:
            return (f"Met {p} at {event} — {p} works at {org} as a {role} and "
                    f"lives in {place}.",
                    _ext([P, O, L], [_fact(p, f"met at {event}", "evt", date=today,
                                           interaction="met"),
                                     _fact(p, f"{role} at {org}", "wrk")],
                         [(p, "works_at", org), (p, "located_in", place)]))
        if k == 1:
            return (f"Called {p} today; their daughter just got into a college "
                    f"in {place}.",
                    _ext([P, L], [_fact(p, "called", "evt", date=today,
                                        interaction="call"),
                                  _fact(p, f"daughter got into a college in {place}",
                                        "fam")]))
        if k == 2:
            return (f"{p} and {q} are married; they moved to {place} last month.",
                    _ext([P, Q, L], [_fact(p, f"moved to {place}", "fam",
                                           parts=[q])],
                         [(p, "spouse", q), (p, "located_in", place),
                          (q, "located_in", place)]))
        if k == 3:
            return (f"{p} introduced me to {q}, who is a {role} at {org}.",
                    _ext([P, Q, O], [_fact(q, f"{role} at {org}", "wrk")],
                         [(p, "knows", q), (p, "knows", "me"), (q, "works_at", org)]))
        if k == 4:
            return (f"Lunch with {p} and {q} yesterday in {place}. {q} is training "
                    f"for a marathon in {MONTHS[month - 1]}.",
                    _ext([P, Q, L], [_fact(p, f"lunch in {place}", "evt", date=yday,
                                           parts=[q], interaction="met"),
                                     _fact(q, "training for a marathon", "hea")]))
        if k == 5:
            day = r.randint(1, 28)
            y = self.today.year + ((month, day) < (self.today.month, self.today.day))
            date = dt.date(y, month, day).isoformat()
            return (f"{p}'s birthday is on {day} {MONTHS[month - 1]}. Remind me to "
                    f"call them.",
                    _ext([P], [_fact(p, "birthday", "fam", date=date, rec="yearly")],
                         loops=[{"person": p, "text": "call for the birthday",
                                 "event_date": date, "event_time": None}]))
        if k == 6:
            return (f"{p} is my cousin from {place}; works at {org}.",
                    _ext([P, O, L], [_fact(p, f"cousin from {place}", "fam")],
                         [(p, "cousin", "me"), (p, "located_in", place),
                          (p, "works_at", org)]))
        if k == 7:
            return (f"Messaged {p} about {topic}; they're switching from {org} to "
                    f"{org2}.",
                    _ext([P, O, O2], [_fact(p, f"messaged about {topic}", "evt",
                                            date=today, interaction="message"),
                                      _fact(p, f"switching from {org} to {org2}",
                                            "wrk")],
                         [(p, "works_at", org2)]))
        if k == 8:
            return (f"{p} reports to {q} at {org}, office in {place2}.",
                    _ext([P, Q, O, L2], [_fact(p, f"reports to {q}", "wrk",
                                               parts=[q])],
                         [(p, "reports_to", q), (p, "works_at", org),
                          (q, "works_at", org), (org, "located_in", place2)]))
        ahead = (4 - self.today.weekday()) % 7 + 7      # "next Friday"
        fri = (self.today + dt.timedelta(days=ahead)).isoformat()
        return (f"Promised {p} I'd send the {topic} notes by next Friday.",
                _ext([P], loops=[{"person": p, "text": f"send the {topic} notes",
                                  "event_date": fri, "event_time": None}]))


# ------------------------------------------------------------ harness
class Run:
    def __init__(self, config_path: str, tmp: str, pace: float, stub: bool):
        with open(config_path) as f:
            raw = yaml.safe_load(f) or {}
        raw["db"] = {"path": os.path.join(tmp, "scale.db"),
                     "media_dir": os.path.join(tmp, "media")}
        raw["server"] = {**raw.get("server", {}), "internal_token": TOKEN,
                         "log_prompts": False}
        raw["embed"] = {"provider": "hash"}
        if stub:                     # any model provider: llm.post is stubbed
            raw["llm"] = {"provider": "gemini"}
        raw.setdefault("chat", {})["small_talk"] = True
        self.cfg = cfg_mod.from_dict(raw)
        self.db = raw["db"]["path"]
        self.c = TestClient(create_app(self.cfg))
        self.h = {"X-User-Id": f"telegram:{UID}", "X-Internal-Token": TOKEN}
        self.pace = pace
        self.n = 0
        self.asks = 0
        self.retries = 0
        self.ask_log: list[dict] = []
        self.c.post("/v1/tenant/tz", json={"tz": TZ}, headers=self.h)
        self.today = dt.datetime.now(ZoneInfo(TZ)).date()

    def size(self) -> dict:
        con = sqlite3.connect(f"file:{self.db}?mode=ro", uri=True)
        try:
            q = lambda sql: con.execute(sql).fetchone()[0]  # noqa: E731
            return {"entities": q("SELECT COUNT(*) FROM entity"),
                    "facts": q("SELECT COUNT(*) FROM fact WHERE status='active'"),
                    "edges": q("SELECT COUNT(*) FROM edge WHERE status='active'")}
        finally:
            con.close()

    def request(self, method: str, path: str, **kw) -> dict:
        """One HTTP request, metered: wall, model time, server's own time."""
        headers = {**self.h, **kw.pop("headers", {})}
        spans = []
        start = len(CALLS)
        for attempt in range(4):
            t0 = time.time()
            r = self.c.request(method, f"/v1{path}", headers=headers, **kw)
            spans.append((t0, time.time()))
            if r.status_code != 503 or attempt == 3:
                break
            # the provider is busy: wait as the server says and retry with
            # the SAME Idempotency-Key, exactly as the bot does
            self.retries += 1
            time.sleep(min(90, max(10, int(r.headers.get("Retry-After", 20)))))
        calls = CALLS[start:]
        wall = sum(hi - lo for lo, hi in spans)
        model = _busy(calls, spans)
        body = r.json() if r.headers.get("content-type", "").startswith(
            "application/json") else {}
        if calls:
            time.sleep(self.pace)
        return {"status": r.status_code, "wall": wall, "model": model,
                "server": wall - model, "calls": calls, "body": body}

    def message(self, text: str, kind: str = "note", ext: dict | None = None,
                listing: dict | None = None) -> dict:
        STUB["kind"], STUB["ext"], STUB["list"] = kind, ext or {}, listing
        self.n += 1
        m = self.request("POST", "/message", json={"text": text},
                         headers={"Idempotency-Key": f"scale-{self.n}"})
        for _ in range(3):                    # answer asks as a user taps them
            refs = m["body"].get("pending_references") or []
            if not refs:
                break
            self.asks += 1
            ref = refs[0]
            pick = next((c["id"] for c in ref.get("candidates", [])
                         if ref["reference"].lower() == c["name"].lower()), None)
            self.ask_log.append({"text": text, "reference": ref["reference"],
                                 "kind": ref.get("kind"),
                                 "candidates": [c["name"] for c in
                                                ref.get("candidates", [])],
                                 "picked": pick is not None})
            s = self.request("POST", f"/references/{ref['id']}/select",
                             json={"candidate_id": pick})
            m = {**m, "body": s["body"], "calls": m["calls"] + s["calls"],
                 "model": m["model"] + s["model"],
                 "server": m["server"] + s["server"]}
        return m


def probes(run: Run, stage: str, k: int) -> list[dict]:
    """The fixed probe set; `k` varies the note/correction text per stage so
    every probe writes something new."""
    org = ORGS[(k * 7) % len(ORGS)]
    topic = TOPICS[k % len(TOPICS)]
    coffee = {"entities": [{"mention": "Arjun Menon", "kind": "person"}],
              "facts": [{"person": "Arjun Menon", "text": f"talked about {topic}",
                         "category": "int", "interaction": "met",
                         "event_date": run.today.isoformat()}]}
    fix = {"entities": [{"mention": "Neha Kapoor", "kind": "person"},
                        {"mention": org, "kind": "org"}],
           "facts": [{"person": "Neha Kapoor", "text": f"runs {org}",
                      "category": "wrk"}],
           "edges": [{"a": "Neha Kapoor", "relation": "leads", "b": org}]}
    plan = [
        ("note", lambda: run.message(
            f"Had coffee with Arjun Menon today, we talked about {topic}.",
            ext=coffee)),
        ("ask_person", lambda: run.message("What do I know about Neha Kapoor?", "question")),
        ("ask_connection", lambda: run.message("How do I know Vikram Rao?", "question")),
        ("ask_org", lambda: run.message("Who do I know at Zoho?", "question")),
        ("ask_window", lambda: run.message("Anything coming up next month?", "question")),
        ("ask_list", lambda: run.message("What's still open on my plate?", "question",
                                         listing={"open": True})),
        ("ask_self", lambda: run.message("When is my next dentist visit?",
                                         "question")),
        ("small_talk", lambda: run.message("hey, good morning!", "chitchat")),
        ("correction", lambda: run.message(
            f"Actually Neha Kapoor runs {org}, not Bloomline.", "correction",
            fix)),
        ("brief", lambda: run.request("GET", "/brief/Arjun Menon")),
        ("card", lambda: run.request("GET", "/facts",
                                     params={"person": "Arjun Menon"})),
        ("overdue", lambda: run.request("GET", "/entities",
                                        params={"view": "overdue"})),
        ("due", lambda: run.request("GET", "/due-briefings")),
    ]
    size = run.size()
    rows = []
    for name, fn in plan:
        m = fn()
        rows.append({"stage": stage, **size, "probe": name,
                     "status": m["status"],
                     "intent": m["body"].get("intent"),
                     "server_ms": round(m["server"] * 1000, 1),
                     "model_s": round(m["model"], 2),
                     "calls": [{k2: (round(v, 2) if isinstance(v, float) else v)
                                for k2, v in c.items()} for c in m["calls"]]})
        tok = sum((c["in"] or 0) for c in m["calls"])
        print(f"   {stage:>8} {name:<15} {m['status']} "
              f"server {m['server'] * 1000:7.1f} ms  model {m['model']:5.2f}s  "
              f"calls {len(m['calls'])}  tokens in {tok}", flush=True)
    return rows


# ------------------------------------------------------------ padding
def pad_dump(dump: dict, target: int, seed: int) -> dict:
    """The persona's own dump plus synthetic people up to `target` entities:
    each a person with ~8 facts (some dated, some loops, some touches), a
    works_at edge into a synthetic org and a knows edge to an earlier one."""
    r = random.Random(seed)
    d = {k: (list(v) if isinstance(v, list) else v) for k, v in dump.items()}
    next_e = max(e["id"] for e in d["entities"]) + 1
    next_f = max((f["id"] for f in d["facts"]), default=0) + 1
    next_n = max((n["id"] for n in d["notes"]), default=0) + 1
    next_g = max((g["id"] for g in d["edges"]), default=0) + 1
    ts = time.time() - 400 * 86400
    today = time.time()
    orgs = []
    people = []
    need = target - len(d["entities"])
    n_orgs = max(1, need // 25)
    cats = ["fam", "wrk", "hea", "int", "pre", "evt"]
    for i in range(need):
        kind = "org" if i < n_orgs else "person"
        name = (f"Synth Org {i}" if kind == "org"
                else f"{r.choice(FIRST)} {r.choice(LAST)} {i}")
        eid = next_e
        next_e += 1
        d["entities"].append({"id": eid, "canonical_name": name, "kind": kind,
                              "importance": 1.0, "created_at": ts,
                              "touch_every_days": None, "touch_every_since": None})
        d["aliases"].append({"entity_id": eid, "name": name})
        (orgs if kind == "org" else people).append(eid)
        if kind == "org":
            continue
        nid = next_n
        next_n += 1
        made = ts + r.random() * 390 * 86400
        d["notes"].append({"id": nid, "raw_transcript": f"(synthetic) {name}",
                           "created_at": made, "revises_note_id": None})
        for j in range(8):
            dated = r.random() < 0.3
            day = time.strftime("%Y-%m-%d", time.localtime(
                today + r.randint(-300, 120) * 86400)) if dated else None
            touch = dated and day <= time.strftime("%Y-%m-%d") and r.random() < 0.5
            d["facts"].append({
                "id": next_f, "entity_id": eid,
                "text": f"{r.choice(TOPICS)} {r.choice(ROLES)} note {j}",
                "category": r.choice(cats), "event_date": day, "event_time": None,
                "recurrence": None, "is_loop": int(not touch and r.random() < 0.05),
                "status": "active", "supersedes_fact_id": None,
                "source_note_id": nid, "created_at": made,
                "interaction": "call" if touch else None})
            d["fact_participants"].append({
                "fact_id": next_f, "entity_id": eid, "role": "subject",
                "source_note_id": nid, "created_at": made})
            next_f += 1
        for b, rel in ((r.choice(orgs), "works_at"),
                       (r.choice(people[:-1]) if len(people) > 1 else None,
                        "knows")):
            if b is None:
                continue
            d["edges"].append({"id": next_g, "entity_a": eid, "entity_b": b,
                               "relation": rel, "attrs": None, "status": "active",
                               "source_note_id": nid, "retracted_note_id": None,
                               "created_at": made})
            next_g += 1
    return d


# ------------------------------------------------------------ report
def summarize(rows: list[dict], growth: list[dict]) -> str:
    out = ["# relationOs scale evaluation", ""]
    out.append("## Probes per graph size")
    out.append("tokens = prompt tokens in / completion tokens out, summed over "
               "the probe's model calls; server = request time minus model time.")
    out.append("")
    stages = list(dict.fromkeys(r["stage"] for r in rows))
    probes_ = list(dict.fromkeys(r["probe"] for r in rows))
    head = "| probe | " + " | ".join(
        f"{s} ({next(r['entities'] for r in rows if r['stage'] == s)} ent, "
        f"{next(r['facts'] for r in rows if r['stage'] == s)} facts)"
        for s in stages) + " |"
    out += [head, "|---" * (len(stages) + 1) + "|"]
    for p in probes_:
        cells = []
        for s in stages:
            r = next((x for x in rows if x["stage"] == s and x["probe"] == p), None)
            if r is None:
                cells.append("")
                continue
            ti = sum(c["in"] or 0 for c in r["calls"])
            if r["status"] != 200:
                cells.append(f"HTTP {r['status']}")
                continue
            to = sum(c["out"] or 0 for c in r["calls"])
            cells.append(f"{ti}/{to} tok · {r['server_ms']:.0f} ms"
                         if r["calls"] else f"— · {r['server_ms']:.0f} ms")
        out.append(f"| {p} | " + " | ".join(cells) + " |")
    if growth:
        out += ["", "## Live chat growth (every note, bucketed by graph size)", "",
                "| entities | notes | calls/note | prompt tok/note | "
                "server ms/note (median) |", "|---|---|---|---|---|"]
        buckets: dict[int, list[dict]] = {}
        for g in growth:
            buckets.setdefault(g["entities"] // 50 * 50, []).append(g)
        for b in sorted(buckets):
            gs = buckets[b]
            out.append(
                f"| {b}–{b + 49} | {len(gs)} | "
                f"{statistics.mean(g['calls'] for g in gs):.1f} | "
                f"{statistics.mean(g['tokens'] for g in gs):.0f} | "
                f"{statistics.median(g['server_ms'] for g in gs):.0f} |")
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--config", required=True)
    ap.add_argument("--notes", type=int, default=120)
    ap.add_argument("--every", type=int, default=30)
    ap.add_argument("--pad", type=int, nargs="*", default=[1000, 3000, 10000])
    ap.add_argument("--pace", type=float, default=1.0)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default="scale_eval.json")
    ap.add_argument("--stub", action="store_true",
                    help="no network: the provider returns the ground truth; "
                         "prompt sizes and server time are still real")
    a = ap.parse_args(argv)
    if a.stub:                       # metered like a real call, answered locally
        global _real_post
        _real_post = _stub_post
        a.pace = 0
    rows: list[dict] = []
    growth: list[dict] = []
    with tempfile.TemporaryDirectory() as tmp:
        run = Run(a.config, tmp, a.pace, a.stub)
        life = Life(a.seed, run.today)
        print("== live chat", flush=True)
        for t, ext in ANCHOR_NOTES:
            run.message(t, ext=ext)
        rows += probes(run, "start", 0)
        for i in range(1, a.notes + 1):
            text, ext = life.note()
            m = run.message(text, ext=ext)
            sz = run.size()
            growth.append({**sz, "text": text, "status": m["status"],
                           "intent": m["body"].get("intent"),
                           "calls": len(m["calls"]),
                           "tokens": sum(c["in"] or 0 for c in m["calls"]),
                           "server_ms": round(m["server"] * 1000, 1)})
            if m["status"] != 200:
                print(f"   note {i}: {m['status']} {str(m['body'])[:160]}")
            if i % a.every == 0:
                print(f"== after {i} notes: {sz}", flush=True)
                rows += probes(run, f"chat{i}", i // a.every)
        live = run.c.get("/v1/export", headers=run.h).json()
        for k, target in enumerate(a.pad):
            dump = pad_dump(live, target, a.seed + k)
            t0 = time.time()
            r = run.c.post("/v1/import/graph", headers=run.h, files={
                "file": ("dump.json", json.dumps(dump), "application/json")})
            print(f"== padded to {target}: restore {r.status_code} in "
                  f"{time.time() - t0:.1f}s {run.size()}", flush=True)
            if r.status_code != 200:
                print(r.text[:400])
                break
            rows += probes(run, f"pad{target}", 10 + k)
        result = {"rows": rows, "growth": growth, "asks": run.asks, "retries": run.retries,
                  "ask_log": run.ask_log,
                  "model_calls": len(CALLS)}
    with open(a.out, "w") as f:
        json.dump(result, f, indent=1, default=str)
    md = os.path.splitext(a.out)[0] + ".md"
    text = summarize(rows, growth)
    with open(md, "w") as f:
        f.write(text)
    print("\n" + text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
