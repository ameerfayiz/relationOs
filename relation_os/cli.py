"""CLI: the whole product loop from a terminal.

  python -m relation_os.cli note  "person: Arjun; int: fountain pens"
  python -m relation_os.cli ask   "what does arjun like"
  python -m relation_os.cli brief Arjun
  python -m relation_os.cli slice Arjun     # token-lean LLM context (§11 format)
"""
from __future__ import annotations

import json
import sys
import time

from . import db
from .engine import Engine
from .extract import RuleExtractor

DB_PATH = "relation_os.db"


def render_path(con, path: list[tuple[str, bool, int]],
                start_id: int | None = None) -> str:
    """§11 PATH line: a traversal chain.
      PATH me -friend-> P3(Aravind) -member_of-> P7(BJP) <-leads- P9(Modiji)
      PATH P10(Davis) -colleague-> P11(abhijith) -spouse-> P16(Archana) ...
    `start_id` is the BFS origin (None or kind=self → "me"). Arrow direction
    preserves the stored edge direction ('<-parent-' reads 'previous node has
    this relation FROM the next node')."""
    if start_id is None:
        head = "me"
    else:
        r = con.execute("SELECT id, canonical_name, kind FROM person WHERE id=?",
                        (start_id,)).fetchone()
        if r is None or r["kind"] == "self":
            head = "me"
        else:
            head = f"P{r['id']}({r['canonical_name']})"
    out = f"PATH {head}"
    for rel, fwd, node in path:
        r = con.execute("SELECT canonical_name FROM person WHERE id=?",
                        (node,)).fetchone()
        name = r["canonical_name"] if r else "?"
        arrow = f" -{rel}-> " if fwd else f" <-{rel}- "
        out += f"{arrow}P{node}({name})"
    return out


def _col(row, name):
    """Row column or None — tolerates rows selected without the column."""
    return row[name] if name in row.keys() else None


def event_suffix(f) -> str:
    """§11 date token: ' @yyyy-mm-dd' with optional ' hh:mm'. Empty if no date."""
    date = _col(f, "event_date")
    if not date:
        return ""
    t = _col(f, "event_time")
    return f" @{date}" + (f" {t}" if t else "")


def shared_participants_suffix(eng: Engine, fact_id: int) -> str:
    """Serialize non-primary shared-fact participants for synthesis context."""
    rows = eng.con.execute(
        "SELECT p.id, p.canonical_name, fp.role FROM fact_participant fp "
        "JOIN fact f ON f.id=fp.fact_id JOIN person p ON p.id=fp.person_id "
        "WHERE fp.tenant_id=? AND fp.fact_id=? AND fp.person_id!=f.person_id "
        "ORDER BY p.id",
        (eng.tenant_id, fact_id)).fetchall()
    if not rows:
        return ""
    people = ", ".join(
        f"P{r['id']}({r['canonical_name']})"
        + (f" as {r['role']}" if r["role"] else "")
        for r in rows)
    return f" | shared with:{people}"


def edge_attr_suffix(e) -> str:
    """§11 edge attrs token: ' {role=engineer since=2024}'. Empty if none."""
    raw = _col(e, "attrs")
    if not raw:
        return ""
    try:
        attrs = json.loads(raw)
    except (ValueError, TypeError):
        return ""
    return (" {" + " ".join(f"{k}={v}" for k, v in sorted(attrs.items())) + "}"
            if attrs else "")


def slice_person(eng: Engine, person: str, k: int = 15) -> str:
    """Serialize the §11 line format for a person named by string.
    Resolves the name, then defers to slice_person_id."""
    from . import er
    r = er.resolve(eng.con, person, person, tenant_id=eng.tenant_id)
    if r.person_id is None:
        return f"(unknown person: {person})"
    return slice_person_id(eng, r.person_id, k)


def slice_person_id(eng: Engine, pid: int, k: int = 15) -> str:
    """Serialize the §11 line format: P-line + top-K facts + 1-hop edges.

    Keyed by person id, never by name: with duplicate people sharing a name,
    re-resolving a name picks one arbitrary fragment, so callers that already
    know the id (synthesis) must not round-trip through ER again.
    A person known only through edges (zero facts) still gets a valid
    slice — relationships are facts too."""
    items = eng.briefing_by_id(pid, top=k)
    con = eng.con
    p = con.execute(
        "SELECT * FROM person WHERE id=? AND tenant_id=?",
        (pid, eng.tenant_id)).fetchone()
    if p is None:
        return f"(unknown person id: {pid})"
    aliases = ",".join(r["name"] for r in con.execute(
        "SELECT name FROM alias WHERE tenant_id=? AND person_id=? AND name<>?",
        (eng.tenant_id, pid, p["canonical_name"])))
    lines = [f"P{pid} {p['canonical_name']}"
             + (f" | k:{p['kind']}" if p["kind"] != "person" else "")
             + (f" | a:{aliases}" if aliases else "")
             + f" | i:{p['importance']:.1f}"]
    for _, f in items:
        d = time.strftime("%y%m%d", time.localtime(f["created_at"]))
        line = (f"F{f['id']} P{f['person_id']} {d} {f['category']} "
                f"{f['text']}{event_suffix(f)}{shared_participants_suffix(eng, f['id'])}")
        if _col(f, "recurrence") == "yearly":
            line += " !yearly"
        if f["is_loop"]:
            line += " !loop"
        lines.append(line)
    for e in con.execute(
            "SELECT e.*, pa.canonical_name na, pb.canonical_name nb FROM edge e "
            "JOIN person pa ON pa.id=e.person_a JOIN person pb ON pb.id=e.person_b "
            "WHERE e.tenant_id=? AND e.status='active' "
            "AND (e.person_a=? OR e.person_b=?)",
            (eng.tenant_id, pid, pid)):
        lines.append(f"E P{e['person_a']}({e['na']}) {e['relation']} "
                     f"P{e['person_b']}({e['nb']}){edge_attr_suffix(e)}")
    for c in con.execute(
            "SELECT channel, value FROM contact WHERE tenant_id=? AND person_id=? "
            "ORDER BY created_at DESC LIMIT 5", (eng.tenant_id, pid)):
        lines.append(f"C P{pid} {c['channel']} {c['value']}")
    for g in con.execute(
            "SELECT item, direction, occasion, event_date FROM gift "
            "WHERE tenant_id=? AND person_id=? ORDER BY created_at DESC LIMIT 8",
            (eng.tenant_id, pid)):
        lines.append(f"G P{pid} {g['direction']} {g['item']}"
                     + (f" ({g['occasion']})" if g["occasion"] else "")
                     + (f" @{g['event_date']}" if g["event_date"] else ""))
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    con = db.connect(DB_PATH)
    tid = db.ensure_tenant(con, "cli")
    eng = Engine(con, RuleExtractor(), tid)
    cmd, arg = argv[1], " ".join(argv[2:])

    if cmd == "note":
        pending = eng.ingest(arg, auto_confirm=False)
        print("saved.")
        for p in pending:
            print(f"  CONFIRM? '{p.mention}' == person#{p.person_id} (P={p.p:.2f})")
    elif cmd == "ask":
        for f in eng.ask(arg):
            print(f"[{f['canonical_name']}/{f['category']}] {f['text']}"
                  f"{event_suffix(f)}")
    elif cmd == "brief":
        for s, f in eng.briefing(arg):
            tag = " (OPEN LOOP)" if f["is_loop"] else ""
            print(f"{s:5.2f}  {f['text']}{event_suffix(f)}{tag}")
    elif cmd == "confirm":            # confirm <dup_id> <target_id>
        dup, target = map(int, arg.split())
        eng.merge_person(dup, target)
        print(f"merged person#{dup} -> person#{target}")
    elif cmd == "slice":
        print(slice_person(eng, arg))
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
