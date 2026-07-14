"""CLI: the whole product loop from a terminal.

  python -m secondbrain.cli note  "person: Arjun; int: fountain pens"
  python -m secondbrain.cli ask   "what does arjun like"
  python -m secondbrain.cli brief Arjun
  python -m secondbrain.cli slice Arjun     # token-lean LLM context (§11 format)
"""
from __future__ import annotations

import sys

from . import db
from .engine import Engine
from .extract import RuleExtractor

DB_PATH = "secondbrain.db"


def event_suffix(f) -> str:
    """§11 date token: ' @yyyy-mm-dd' with optional ' hh:mm'. Empty if no date."""
    if not f["event_date"]:
        return ""
    t = f["event_time"] if "event_time" in f.keys() else None
    return f" @{f['event_date']}" + (f" {t}" if t else "")


def slice_person(eng: Engine, person: str, k: int = 15) -> str:
    """Serialize the §11 line format: P-line + top-K facts + 1-hop edges.
    A person known only through edges (zero facts) still gets a valid
    slice — relationships are facts too."""
    from . import er
    r = er.resolve(eng.con, person, person)
    if r.person_id is None:
        return f"(unknown person: {person})"
    pid = r.person_id
    items = eng.briefing(person, top=k)
    con = eng.con
    p = con.execute("SELECT * FROM person WHERE id=?", (pid,)).fetchone()
    aliases = ",".join(r["name"] for r in con.execute(
        "SELECT name FROM alias WHERE person_id=? AND name<>?",
        (pid, p["canonical_name"])))
    lines = [f"P{pid} {p['canonical_name']}"
             + (f" | a:{aliases}" if aliases else "")
             + f" | i:{p['importance']:.1f}"]
    for _, f in items:
        d = __import__("time").strftime("%y%m%d", __import__("time").localtime(f["created_at"]))
        line = f"F{f['id']} P{pid} {d} {f['category']} {f['text']}{event_suffix(f)}"
        if f["is_loop"]:
            line += " !loop"
        lines.append(line)
    for e in con.execute(
            "SELECT e.*, pa.canonical_name na, pb.canonical_name nb FROM edge e "
            "JOIN person pa ON pa.id=e.person_a JOIN person pb ON pb.id=e.person_b "
            "WHERE e.person_a=? OR e.person_b=?", (pid, pid)):
        lines.append(f"E P{e['person_a']}({e['na']}) {e['relation']} P{e['person_b']}({e['nb']})")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 1
    con = db.connect(DB_PATH)
    eng = Engine(con, RuleExtractor())
    cmd, arg = argv[1], " ".join(argv[2:])

    if cmd == "note":
        pending = eng.ingest(arg, auto_confirm=False)
        print("saved.")
        for p in pending:
            print(f"  CONFIRM? '{p.mention}' == person#{p.person_id} (P={p.p:.2f})")
    elif cmd == "ask":
        for f in eng.ask(arg):
            print(f"[{f['canonical_name']}/{f['category']}] {f['text']}")
    elif cmd == "brief":
        for s, f in eng.briefing(arg):
            tag = " (OPEN LOOP)" if f["is_loop"] else ""
            print(f"{s:5.2f}  {f['text']}{tag}")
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
