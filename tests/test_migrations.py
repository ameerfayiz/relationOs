"""Schema versioning, migration and backup (db.py).

The database records its schema version (`PRAGMA user_version`); migrations
are numbered, never edited once released, and each one is atomic with its
version bump. Opening a file never migrates it: only `db.upgrade_file` does,
and it backs the file up first (the server at startup, `relation-os migrate`
by hand). Before this, every connect() — the CLI's included, against the live
server's file — ran schema changes inferred from the file's state, and nothing
recorded what shape a file was in.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import stat

import pytest

from relation_os import cli, db
from relation_os import config as cfg_mod
from relation_os.engine import Engine
from relation_os.extract import RuleExtractor
from tests.conftest import V1Engine, v1_database

# The released v1 schema. Changing SCHEMA changes what migration 1 creates —
# and every existing database was created by the OLD text. A schema change is
# a new Migration at the end of db.MIGRATIONS, never an edit here.
BASELINE_SHA256 = "02299a9f292cc68f694850fd8db82528e3b2cd3941854d525e6b68819520308b"


def _shape(con) -> dict:
    """Tables (columns with type/notnull/default/pk), indexes, triggers."""
    con.row_factory = sqlite3.Row
    out = {}
    for r in con.execute("SELECT type, name, tbl_name FROM sqlite_master "
                         "WHERE name NOT LIKE 'sqlite_%'"):
        t, n = r["type"], r["name"]
        if t == "table":
            out[(t, n)] = sorted(
                (c["name"], c["type"], c["notnull"], c["dflt_value"], c["pk"])
                for c in con.execute(f"PRAGMA table_info('{n}')"))
        elif t == "index":
            out[(t, n)] = (r["tbl_name"], [c["name"] for c in
                                           con.execute(f"PRAGMA index_info('{n}')")])
        else:
            out[(t, n)] = r["tbl_name"]
    return out


def _seed(path: str, *, release: int | None = None) -> None:
    """A current file with a graph in it, or (release=1) the same graph in a
    file as schema v1 wrote it."""
    if release == 1:
        con, tids = v1_database(path)
        eng = V1Engine(con, RuleExtractor(), tids["cli"])
    else:
        con = db.connect(path)
        eng = Engine(con, RuleExtractor(), db.ensure_tenant(con, db.CLI_IDENTITY))
    eng.ingest("person: Arjun; alias: AJ; int: fountain pens")
    eng.ingest("person: Ma Clg Keerthana; wrk: works at Zoho")
    con.close()


def _unversioned(path: str) -> str:
    """A file as every release before versioning wrote it: the v1 shape (which
    migration 1 adopts) at user_version 0."""
    _seed(path, release=1)
    con = sqlite3.connect(path)
    con.execute("PRAGMA user_version=0")
    con.commit()
    con.close()
    return path


def _digest(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def _version(path: str) -> int:
    con = sqlite3.connect(path)
    try:
        return con.execute("PRAGMA user_version").fetchone()[0]
    finally:
        con.close()


def _facts(path: str) -> list[str]:
    con = sqlite3.connect(path)
    try:
        return sorted(r[0] for r in con.execute("SELECT text FROM fact"))
    finally:
        con.close()


@pytest.fixture
def two_more_steps(monkeypatch):
    """Simulate a later release: two more steps appended to the registry."""
    seen = []
    n = db.SCHEMA_VERSION

    def step(v):
        def apply(con):
            seen.append((v, db.schema_version(con)))
            con.execute(f"CREATE TABLE t{v}(x)")
        return apply
    steps = db.MIGRATIONS + (db.Migration(n + 1, f"add t{n + 1}", step(n + 1)),
                             db.Migration(n + 2, f"add t{n + 2}", step(n + 2)))
    monkeypatch.setattr(db, "MIGRATIONS", steps)
    monkeypatch.setattr(db, "SCHEMA_VERSION", n + 2)
    return seen


# --------------------------------------------------------------- versions

def test_the_baseline_schema_is_frozen():
    assert hashlib.sha256(db.SCHEMA.encode()).hexdigest() == BASELINE_SHA256, (
        "db.SCHEMA is the released v1 baseline: add a numbered Migration to "
        "db.MIGRATIONS instead of editing it")


def test_versions_are_one_through_n_in_order():
    assert [m.version for m in db.MIGRATIONS] == list(range(1, db.SCHEMA_VERSION + 1))


def test_a_new_database_is_created_at_the_latest_version(tmp_path):
    path = str(tmp_path / "g.db")
    con = db.connect(path)
    assert db.schema_version(con) == db.SCHEMA_VERSION
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert con.execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_opening_a_current_database_changes_nothing(tmp_path, monkeypatch):
    """The CLI used to run the whole schema script and the column fixes on
    every open — DDL from a second process against the server's live file."""
    path = str(tmp_path / "g.db")
    _seed(path)
    statements = []
    real_open = db._open

    def traced(*a, **k):
        con = real_open(*a, **k)
        con.set_trace_callback(statements.append)
        return con
    monkeypatch.setattr(db, "_open", traced)
    monkeypatch.setattr(db, "migrate", lambda con: pytest.fail("migrated on open"))
    db.connect(path).close()
    writes = [s for s in statements if s.split()[0].upper() in
              ("CREATE", "ALTER", "DROP", "INSERT", "UPDATE", "DELETE", "BEGIN")
              or "user_version=" in s.replace(" ", "")]
    assert writes == []


def test_an_older_database_is_refused_not_migrated(tmp_path):
    path = _unversioned(str(tmp_path / "old.db"))
    before = _digest(path)
    with pytest.raises(db.SchemaError, match="relation-os migrate"):
        db.connect(path)
    assert _digest(path) == before


def test_a_newer_database_is_refused_everywhere(tmp_path):
    """A downgrade must never open (or 'migrate') a file it does not understand."""
    path = str(tmp_path / "g.db")
    _seed(path)
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    con.commit()
    con.close()
    before = _digest(path)
    for attempt in (lambda: db.connect(path), lambda: db.connect(path, upgrade=True),
                    lambda: db.upgrade_file(path), lambda: db.inspect(path)):
        with pytest.raises(db.SchemaError, match="newer than this relation-os"):
            attempt()
    assert _digest(path) == before
    assert not (tmp_path / "backups").exists()


def test_inspect_is_read_only_and_creates_nothing(tmp_path):
    missing = tmp_path / "none.db"
    st = db.inspect(str(missing))
    assert (st.exists, st.version, st.current) == (False, 0, False)
    assert not missing.exists()
    path = _unversioned(str(tmp_path / "old.db"))
    before = _digest(path)
    st = db.inspect(path)
    assert (st.exists, st.version) == (True, 0)
    assert [m.version for m in st.pending] == [m.version for m in db.MIGRATIONS]
    assert _digest(path) == before


# -------------------------------------------------------------- upgrading

def test_upgrade_backs_up_then_migrates_and_keeps_every_row(tmp_path):
    path = _unversioned(str(tmp_path / "old.db"))
    facts = _facts(path)
    up = db.upgrade_file(path)
    assert (up.from_version, up.to_version) == (0, db.SCHEMA_VERSION)
    assert up.applied and up.backup_path.startswith(str(tmp_path / "backups"))
    assert _version(up.backup_path) == 0           # the file as it was
    assert _facts(up.backup_path) == facts
    assert _version(path) == db.SCHEMA_VERSION
    assert _facts(path) == facts
    con = db.connect(path)
    assert _shape(con) == _shape(db.connect(":memory:"))
    eng = Engine(con, RuleExtractor(), db.ensure_tenant(con, db.CLI_IDENTITY))
    assert any("pens" in f["text"] for f in eng.ask("pens"))

    again = db.upgrade_file(path)                  # current: untouched, no backup
    assert (again.applied, again.backup_path) == ((), None)
    assert len(os.listdir(tmp_path / "backups")) == 1


def test_adopting_a_file_from_before_the_entity_rename(tmp_path):
    """Migration 1 carries the frozen person -> entity rename: a file still
    holding the old names reaches exactly the fresh shape, rows intact."""
    path = str(tmp_path / "old.db")
    _seed(path, release=1)
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE entity RENAME TO person")
    for table, old, new in db._ENTITY_COLUMN_RENAMES:
        con.execute(f"ALTER TABLE {table} RENAME COLUMN {new} TO {old}")
    con.execute("PRAGMA user_version=0")
    con.commit()
    con.close()
    facts = _facts(path)
    db.upgrade_file(path)
    con = db.connect(path)
    assert _shape(con) == _shape(db.connect(":memory:"))
    assert _facts(path) == facts


def test_a_failing_step_leaves_the_file_at_its_previous_version(tmp_path, monkeypatch):
    path = str(tmp_path / "g.db")
    _seed(path)

    def broken(con):
        con.execute("CREATE TABLE half_done(x)")
        raise RuntimeError("step failed midway")
    n = db.SCHEMA_VERSION
    monkeypatch.setattr(db, "MIGRATIONS",
                        db.MIGRATIONS + (db.Migration(n + 1, "broken", broken),))
    monkeypatch.setattr(db, "SCHEMA_VERSION", n + 1)
    with pytest.raises(RuntimeError, match="midway"):
        db.upgrade_file(path)
    assert _version(path) == n
    con = sqlite3.connect(path)
    assert con.execute("SELECT 1 FROM sqlite_master WHERE name='half_done'").fetchone() is None
    assert len(os.listdir(tmp_path / "backups")) == 1  # the way back is there


def test_steps_apply_in_order_each_from_its_predecessor(tmp_path, two_more_steps):
    n = db.SCHEMA_VERSION - 2                 # the release before the fixture's
    path = str(tmp_path / "g.db")
    con = db.connect(path)                    # a new file replays every step
    assert two_more_steps == [(n + 1, n), (n + 2, n + 1)]
    assert db.schema_version(con) == n + 2
    con.close()

    old = str(tmp_path / "old.db")
    two_more_steps.clear()
    v1_database(old)[0].close()               # a v1 file from an earlier release
    up = db.upgrade_file(old)
    assert (up.from_version, up.to_version) == (1, n + 2)
    assert two_more_steps == [(n + 1, n), (n + 2, n + 1)]
    assert [a.split()[0] for a in up.applied] == [
        f"v{v}" for v in range(2, n + 3)]     # every step, each once, in order


def test_the_statement_splitter_keeps_a_trigger_body_whole():
    stmts = db._statements(db.SCHEMA)
    trigger = [s for s in stmts if s.upper().startswith("CREATE TRIGGER")]
    assert len(trigger) == 1 and "INSERT INTO fact_fts" in trigger[0]
    assert trigger[0].rstrip().upper().endswith("END;")
    with pytest.raises(ValueError, match="incomplete"):
        db._statements("CREATE TABLE x(a")


# ----------------------------------------------------------------- backup

def test_backup_holds_committed_data_still_in_the_wal(tmp_path):
    """A plain copy of the .db file alone misses what sits in the -wal; the
    online backup API reads through it."""
    path = str(tmp_path / "g.db")
    con = db.connect(path)
    con.execute("PRAGMA wal_autocheckpoint=0")       # keep writes in the WAL
    eng = Engine(con, RuleExtractor(), db.ensure_tenant(con, db.CLI_IDENTITY))
    eng.ingest("person: Arjun; int: fountain pens")
    assert os.path.getsize(path + "-wal") > 0
    import shutil
    naive = shutil.copy(path, tmp_path / "naive.db")     # `cp` of the main file
    assert sqlite3.connect(naive).execute(
        "SELECT 1 FROM sqlite_master WHERE name='fact'").fetchone() is None
    b = db.backup(path, str(tmp_path / "copy.db"))
    assert _facts(b.path) == ["fountain pens"]
    assert b.version == db.SCHEMA_VERSION


def test_backup_is_a_snapshot_of_committed_data_only(tmp_path):
    path = str(tmp_path / "g.db")
    _seed(path)
    writer = db.connect(path)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO meta(key, value) VALUES('uncommitted', 'x')")
    b = db.backup(path, str(tmp_path / "copy.db"))   # while the write is open
    writer.commit()
    copy = sqlite3.connect(b.path)
    assert copy.execute("SELECT 1 FROM meta WHERE key='uncommitted'").fetchone() is None
    assert copy.execute("PRAGMA quick_check").fetchone()[0] == "ok"


def test_backup_is_one_private_file(tmp_path):
    path = str(tmp_path / "g.db")
    _seed(path)
    b = db.backup(path, str(tmp_path / "out" / "copy.db"))
    assert stat.S_IMODE(os.stat(b.path).st_mode) == 0o600   # people's private lives
    con = sqlite3.connect(b.path)
    assert con.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    con.close()
    assert sorted(os.listdir(tmp_path / "out")) == ["copy.db"]   # no -wal, no .partial


def test_backup_refuses_what_it_cannot_do_cleanly(tmp_path):
    path = str(tmp_path / "g.db")
    _seed(path)
    dest = tmp_path / "copy.db"
    dest.write_text("an earlier backup")
    with pytest.raises(FileExistsError):
        db.backup(path, str(dest))
    assert dest.read_text() == "an earlier backup"
    with pytest.raises(FileNotFoundError):
        db.backup(str(tmp_path / "none.db"), str(tmp_path / "x.db"))
    with pytest.raises(ValueError):
        db.backup(":memory:", str(tmp_path / "y.db"))
    assert not list(tmp_path.glob("*.partial"))


# -------------------------------------------------------------------- CLI

def _cfg(tmp_path, db_path) -> str:
    conf = tmp_path / "c.yaml"
    conf.write_text(f"db: {{path: {db_path}}}\n")
    return str(conf)


def test_cli_graph_commands_refuse_an_older_file(tmp_path):
    path = _unversioned(str(tmp_path / "old.db"))
    before = _digest(path)
    with pytest.raises(SystemExit, match="relation-os migrate"):
        cli.main(["relation-os", "--config", _cfg(tmp_path, path), "ask", "pens"])
    assert _digest(path) == before


def test_cli_migrate_check_then_migrate(tmp_path, capsys):
    path = _unversioned(str(tmp_path / "old.db"))
    argv = ["relation-os", "--config", _cfg(tmp_path, path), "migrate"]
    assert cli.main(argv + ["--check"]) == 1          # pending: deploy scripts stop
    assert _version(path) == 0
    assert cli.main(argv) == 0
    out = capsys.readouterr().out
    assert "backup:" in out and f"v0 -> v{db.SCHEMA_VERSION}" in out
    assert _version(path) == db.SCHEMA_VERSION
    assert cli.main(argv + ["--check"]) == 0
    assert cli.main(["relation-os", "--config", _cfg(tmp_path, path), "ask", "pens"]) == 0


def test_cli_migrate_check_on_no_database_creates_none(tmp_path):
    path = tmp_path / "none.db"
    assert cli.main(["relation-os", "--config", _cfg(tmp_path, path),
                     "migrate", "--check"]) == 0
    assert not path.exists()


def test_cli_backup_default_and_directory_destinations(tmp_path, capsys):
    path = str(tmp_path / "g.db")
    _seed(path)
    conf = _cfg(tmp_path, path)
    assert cli.main(["relation-os", "--config", conf, "backup"]) == 0
    assert len(os.listdir(tmp_path / "backups")) == 1
    elsewhere = tmp_path / "offsite"
    elsewhere.mkdir()
    assert cli.main(["relation-os", "--config", conf, "backup", str(elsewhere)]) == 0
    [copy] = os.listdir(elsewhere)
    assert _facts(str(elsewhere / copy)) == _facts(path)
    assert "photos are files" in capsys.readouterr().out
    with pytest.raises(SystemExit, match="exists"):
        cli.main(["relation-os", "--config", conf, "backup", str(elsewhere / copy)])


# ----------------------------------------------------------------- server

def test_server_startup_upgrades_after_a_backup(tmp_path):
    path = _unversioned(str(tmp_path / "old.db"))
    store = cfg_mod.open_store(cfg_mod.Config(db_path=path), upgrade=True)
    assert store.upgrade.applied and os.path.exists(store.upgrade.backup_path)
    assert db.schema_version(store.con) == db.SCHEMA_VERSION


def test_server_refuses_a_newer_database_with_one_line(tmp_path):
    from relation_os import server as server_mod
    path = str(tmp_path / "g.db")
    _seed(path)
    con = sqlite3.connect(path)
    con.execute(f"PRAGMA user_version={db.SCHEMA_VERSION + 1}")
    con.commit()
    con.close()
    conf = tmp_path / "c.yaml"
    conf.write_text(f"db: {{path: {path}, media_dir: {tmp_path / 'media'}}}\n"
                    f"server: {{internal_token: {'t' * 32}}}\n")
    with pytest.raises(SystemExit, match="^database error: .*newer"):
        server_mod.main(["--config", str(conf)])
