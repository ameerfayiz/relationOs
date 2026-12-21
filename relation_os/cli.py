"""relation-os: one command for the whole package.

  relation-os init-config [PATH|-] [--docker] [--force]  # write a config.yaml
  relation-os serve       [--config PATH]   # HTTP API (needs relation-os[server])
  relation-os bot         [--config PATH]   # Telegram bot (talks to the API)
  relation-os calibrate   [--config PATH]   # propose correction thresholds
  relation-os migrate     [--check]         # back up, then upgrade the schema
  relation-os backup      [DEST]            # consistent copy, safe while serving

  relation-os note  "person: Arjun; int: fountain pens"   # grammar-mode ingest
  relation-os ask   "what does arjun like"
  relation-os brief Arjun
  relation-os confirm <dup_id> <target_id>  # merge a gray-zone duplicate
  relation-os slice Arjun                   # token-lean LLM context (§11 format)
  relation-os export [out.json]             # the 'cli' graph as JSON
  relation-os import-contacts contacts.csv  # CSV/vCard: ADDS people
  relation-os import-graph dump.json --replace   # REPLACES the 'cli' graph

Every command takes --config PATH (default ./config.yaml, else built-in
defaults). The graph commands work on their own 'cli' tenant in the configured
database; Telegram users' graphs are reached through the API, never here — the
server is the sole writer of a database it serves (invariant 5).
`migrate` and `backup` work on the whole file: `migrate` while the server is
stopped (or just restart the server — it upgrades at startup, after a backup),
`backup` at any time. `python -m relation_os ...` is the same command.
"""
from __future__ import annotations

import datetime as _dt
import importlib
import json
import os
import sys

from . import config as cfg_mod
from . import db, importer
from .engine import Engine
from .extract import RuleExtractor, date_label, occurrence_from, repeat_label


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
        r = con.execute("SELECT id, canonical_name, kind FROM entity WHERE id=?",
                        (start_id,)).fetchone()
        if r is None or r["kind"] == "self":
            head = "me"
        else:
            head = f"P{r['id']}({r['canonical_name']})"
    out = f"PATH {head}"
    for rel, fwd, node in path:
        r = con.execute("SELECT canonical_name FROM entity WHERE id=?",
                        (node,)).fetchone()
        name = r["canonical_name"] if r else "?"
        arrow = f" -{rel}-> " if fwd else f" <-{rel}- "
        out += f"{arrow}P{node}({name})"
    return out


def _col(row, name):
    """Row column or None — tolerates rows selected without the column."""
    return row[name] if name in row.keys() else None


def event_suffix(f, today: _dt.date | None = None) -> str:
    """§11 date token: ' @yyyy-mm-dd [hh:mm] (Ddd D Mon)'. Empty if no date.

    The calendar label is precomputed here — the ONE place an event_date
    becomes rendered text — so no consumer (synthesis prompt, slice, bot
    receipt) ever derives a weekday from the ISO date; that is calendar
    arithmetic and models get it wrong (invariant 11: the bot called Friday
    2026-07-24 "this Thursday"). A series (recurrence) labels its RULE
    instead — '(every Mon)', '(yearly on 12 Aug)' — since the stored date is
    its first occurrence, and with `today` its next one too ('next Mon 28
    Dec'), so "when is my next standup?" is copied, never computed."""
    date = _col(f, "event_date")
    if not date:
        return ""
    t = _col(f, "event_time")
    rule = _col(f, "recurrence")
    label = repeat_label(rule, date) if rule else date_label(date)
    if label and rule and today is not None:
        try:
            nxt = occurrence_from(_dt.date.fromisoformat(date), rule, today)
        except ValueError:
            nxt = None
        if nxt is not None:
            label += f", next {date_label(nxt.isoformat())}"
    return (f" @{date}" + (f" {t}" if t else "")
            + (f" ({label})" if label else ""))


def shared_participants_suffix(eng: Engine, fact_id: int) -> str:
    """Serialize non-primary shared-fact participants for synthesis context."""
    rows = eng.con.execute(
        "SELECT p.id, p.canonical_name, fp.role FROM fact_participant fp "
        "JOIN fact f ON f.id=fp.fact_id JOIN entity p ON p.id=fp.entity_id "
        "WHERE fp.tenant_id=? AND fp.fact_id=? AND fp.entity_id!=f.entity_id "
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


def slice_entity(eng: Engine, person: str, k: int = 15) -> str:
    """Serialize the §11 line format for a person named by string.
    Resolves the name, then defers to slice_entity_id."""
    from . import er
    r = er.resolve(eng.con, person, person, tenant_id=eng.tenant_id)
    if r.entity_id is None:
        return f"(unknown person: {person})"
    return slice_entity_id(eng, r.entity_id, k)


def slice_entity_id(eng: Engine, pid: int, k: int = 15) -> str:
    """Serialize the §11 line format: P-line + top-K facts + 1-hop edges.

    Keyed by person id, never by name: with duplicate people sharing a name,
    re-resolving a name picks one arbitrary fragment, so callers that already
    know the id (synthesis) must not round-trip through ER again.
    A person known only through edges (zero facts) still gets a valid
    slice — relationships are facts too."""
    items = eng.briefing_by_id(pid, top=k)
    con = eng.con
    p = con.execute(
        "SELECT * FROM entity WHERE id=? AND tenant_id=?",
        (pid, eng.tenant_id)).fetchone()
    if p is None:
        return f"(unknown person id: {pid})"
    aliases = ",".join(r["name"] for r in con.execute(
        "SELECT name FROM alias WHERE tenant_id=? AND entity_id=? AND name<>?",
        (eng.tenant_id, pid, p["canonical_name"])))
    # Last touch: the channel and a precomputed distance (invariant 11), so
    # "when did I last see Arjun?" is copied from the line, never subtracted.
    touch = eng.last_touch([pid]).get(pid)
    lines = [f"P{pid} {p['canonical_name']}"
             + (f" | k:{p['kind']}" if p["kind"] != "person" else "")
             + (f" | a:{aliases}" if aliases else "")
             + f" | i:{p['importance']:.1f}"
             + (f" | l:{touch[1]} {eng.day_delta_phrase(touch[0])}"
                if touch and touch[0] else "")]
    for _, f in items:
        d = eng.local_stamp(f["created_at"])        # tenant-tz 'yymmdd HH:MM'
        line = (f"F{f['id']} P{f['entity_id']} {d} {f['category']} "
                f"{f['text']}{event_suffix(f, eng.today_date())}"
                f"{shared_participants_suffix(eng, f['id'])}")
        if f["is_loop"]:
            line += " !loop"
        line += f" ({eng.age_phrase(f['created_at'])})"  # trailing (…ago), invariant 11
        lines.append(line)
    for e in con.execute(
            "SELECT e.*, pa.canonical_name na, pb.canonical_name nb FROM edge e "
            "JOIN entity pa ON pa.id=e.entity_a JOIN entity pb ON pb.id=e.entity_b "
            "WHERE e.tenant_id=? AND e.status='active' "
            "AND (e.entity_a=? OR e.entity_b=?)",
            (eng.tenant_id, pid, pid)):
        lines.append(f"E P{e['entity_a']}({e['na']}) {e['relation']} "
                     f"P{e['entity_b']}({e['nb']}){edge_attr_suffix(e)}")
    for c in eng.contacts(pid, 5):
        lines.append(f"C P{pid} {c['channel']} {c['value']}")
    for g in con.execute(
            "SELECT item, direction, occasion, event_date FROM gift "
            "WHERE tenant_id=? AND entity_id=? AND status='active' "
            "ORDER BY created_at DESC LIMIT 8",
            (eng.tenant_id, pid)):
        lines.append(f"G P{pid} {g['direction']} {g['item']}"
                     + (f" ({g['occasion']})" if g["occasion"] else "")
                     + (f" @{g['event_date']}" if g["event_date"] else ""))
    return "\n".join(lines)


def _init_config(args: list[str]) -> int:
    """Write a config.yaml from the packaged template with a fresh token.
    Refuses to overwrite: an existing file holds keys and the token."""
    docker, force = "--docker" in args, "--force" in args
    paths = [a for a in args if not a.startswith("--")]
    path = paths[0] if paths else cfg_mod.DEFAULT_PATH
    text = cfg_mod.render_config(docker=docker)
    if path == "-":
        sys.stdout.write(text)
        return 0
    if os.path.exists(path) and not force:
        print(f"{path} exists — not overwriting (pass --force to replace it)")
        return 1
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, 0o600)                 # it holds API keys and the token
    print(f"wrote {path} with a fresh server.internal_token; "
          f"add your API keys and telegram.bot_token")
    return 0


def _migrate(cfg: cfg_mod.Config, args: list[str]) -> int:
    """`migrate --check`: report, exit 1 if steps are pending (for deploy
    scripts). `migrate`: back up, then apply them (db.upgrade_file — the same
    path the server takes at startup)."""
    st = db.inspect(cfg.db_path)
    print(f"database: {cfg.db_path}")
    if not st.exists:
        print(f"no database yet — it is created at schema v{db.SCHEMA_VERSION} "
              f"on first use")
        return 0
    print(f"schema:   v{st.version} (this relation-os: v{db.SCHEMA_VERSION})")
    if st.current:
        print("up to date")
        return 0
    for m in st.pending:
        print(f"  pending v{m.version}: {m.name}")
    if "--check" in args:
        return 1
    up = db.upgrade_file(cfg.db_path)
    print(f"backup:   {up.backup_path}")
    print(f"migrated: v{up.from_version} -> v{up.to_version}")
    return 0


def _backup(cfg: cfg_mod.Config, args: list[str]) -> int:
    """`backup [DEST]`: DEST a file, or a directory to write a stamped file
    into; default <db dir>/backups/. The photos in db.media_dir are files, not
    part of the database: copy that directory too."""
    dest = args[0] if args else db.backup_path(cfg.db_path)
    if os.path.isdir(dest):
        dest = db.backup_path(cfg.db_path, backup_dir=dest)
    b = db.backup(cfg.db_path, dest)
    print(f"backed up {cfg.db_path} -> {b.path} "
          f"(schema v{b.version}, {b.size} bytes, integrity ok)")
    print(f"photos are files, not in the database: also copy {cfg.media_dir}/")
    return 0


# Whole-file storage commands: no tenant, no embedder, and they must work on a
# file of ANY schema version — so they never go through open_store.
_STORE_COMMANDS = {"migrate": _migrate, "backup": _backup}

# Commands that run a whole program (module, the pip extra its third-party
# imports come from or None); each program owns its own config handling.
_PROGRAMS = {"serve": ("server", "server"), "bot": ("telegram_bot", None),
             "calibrate": ("calibrate", None)}
_GRAPH_COMMANDS = {"note", "ask", "brief", "confirm", "slice", "export",
                   "import-contacts", "import-graph"}


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv if argv is None else argv
    path, args = cfg_mod.split_config_arg(argv[1:])
    if not args or args[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0 if args else 1
    cmd, rest = args[0], args[1:]
    if cmd == "init-config":
        return _init_config(rest)
    if cmd in _PROGRAMS:
        module, extra = _PROGRAMS[cmd]
        try:
            program = importlib.import_module(f".{module}", __package__)
        except ModuleNotFoundError as e:
            # Only a missing third-party module is an install problem; a
            # missing module of our own is a real bug and must surface.
            if extra is None or (e.name or "").partition(".")[0] == __package__:
                raise
            raise SystemExit(f"relation-os {cmd} needs the [{extra}] extra "
                             f"(missing module {e.name!r}): "
                             f"pip install 'relation-os[{extra}]'") from None
        return program.main(["--config", path] if path else [])
    if cmd not in _GRAPH_COMMANDS and cmd not in _STORE_COMMANDS:
        print(f"unknown command: {cmd}\n{__doc__}")   # before opening (creating) a DB
        return 1
    cfg = cfg_mod.load_for_cli(path)
    try:
        if cmd in _STORE_COMMANDS:
            return _STORE_COMMANDS[cmd](cfg, rest)
        # Grammar-mode graph commands: the configured database and embedder
        # (open_store reconciles the vector space), the deterministic extractor.
        # An outdated schema is refused here, never migrated (only `migrate`
        # and the server upgrade a file).
        store = cfg_mod.open_store(cfg)
    except (db.SchemaError, OSError, ValueError) as exc:
        raise SystemExit(f"{cmd}: {exc}") from None
    con, embedder = store.con, store.embedder
    tid = db.ensure_tenant(con, db.CLI_IDENTITY)
    # The media store too: `import-graph --replace` sweeps the photo files its
    # replaced rows named, exactly as the server's restore does.
    eng = Engine(con, RuleExtractor(), tid, embedder=embedder,
                 media=cfg_mod.build_media_store(cfg))
    arg = " ".join(rest)

    if cmd == "note":
        pending = eng.ingest(arg, auto_confirm=False)
        print("saved.")
        for p in pending:
            print(f"  CONFIRM? '{p.mention}' == person#{p.entity_id} (P={p.p:.2f})")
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
        eng.merge_entity(dup, target)
        print(f"merged person#{dup} -> person#{target}")
    elif cmd == "slice":
        print(slice_entity(eng, arg))
    elif cmd == "export":             # export [path] — full tenant JSON backup
        payload = json.dumps(eng.export(), indent=2, sort_keys=True)
        if arg:
            with open(arg, "w") as fh:
                fh.write(payload)
            print(f"exported to {arg}")
        else:
            print(payload)
    elif cmd == "import-contacts":     # import-contacts <file.csv|file.vcf>
        if not arg:
            print("usage: import-contacts <file.csv|file.vcf>")
            return 1
        with open(arg) as fh:
            entries = importer.parse(fh.read(), arg)
        if not entries:
            print("no contacts found")
            return 1
        r = eng.import_contacts(entries, source=arg)
        print(f"imported {len(entries)}: {len(r['created'])} new, "
              f"{len(r['merged'])} merged into existing")
        for x in r["needs_review"]:
            print(f"  REVIEW? '{x['name']}' may be person#{x['target_id']} "
                  f"(P={x['p']}) -> confirm {x['dup_id']} {x['target_id']}")
    elif cmd == "import-graph":        # import-graph <dump.json> --replace
        # The flag is the confirmation: this DELETES the tenant's whole graph
        # before loading the dump, and a typo'd path must not cost a graph.
        args = arg.split()
        path = next((a for a in args if a != "--replace"), "")
        if not path:
            print("usage: import-graph <dump.json> --replace")
            return 1
        if "--replace" not in args:
            print(f"import-graph REPLACES the whole 'cli' graph with {path}: "
                  f"every entity, fact, note and edge here is deleted first "
                  f"(nothing is merged, so nothing can conflict).\n"
                  f"Export a backup first, then re-run with --replace to confirm.")
            return 1
        with open(path) as fh:
            payload = json.load(fh)
        r = eng.import_graph(eng.prepare_import(payload))
        new, old = r["restored"], r["removed"]
        print(f"restored {new['entities']} entities, {new['facts']} facts, "
              f"{new['edges']} edges, {new['notes']} notes from {path} "
              f"(replaced {old['entity']} entities / {old['fact']} facts)")
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
