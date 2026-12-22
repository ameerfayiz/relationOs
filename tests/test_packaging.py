"""Distribution contract: relationOs installs as a package (`relation-os`),
is configured by one strict YAML file, and deploys as one Docker image.

Pinned here:
  * the packaged config template documents every key and equals the defaults;
    `init-config` renders it with a fresh token, for a host or a container;
  * the loader refuses what it cannot use (unknown keys, a missing or
    unreadable explicit path) instead of falling back to defaults;
  * every entry point routes through the config it was given — the CLI once
    hard-coded ./relation_os.db and ignored config.yaml altogether;
  * a core install (no [server] extra) runs the CLI and the bot, and `serve`
    names the extra it needs;
  * pyproject, constraints.txt, Dockerfile, compose.yaml and .dockerignore agree
    with each other and with `config.DOCKER_OVERRIDES`.
"""
from __future__ import annotations

import dataclasses
import os
import re
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
import yaml

from relation_os import cli, db
from relation_os import config as cfg_mod
from relation_os.embed import HashEmbedder

ROOT = Path(__file__).resolve().parent.parent


def _pyproject() -> dict:
    return tomllib.loads((ROOT / "pyproject.toml").read_text())


def _dist_name(requirement: str) -> str:
    """PEP 503 normalized distribution name of a requirement / pin line."""
    name = re.match(r"[A-Za-z0-9._-]+", requirement.strip()).group(0)
    return re.sub(r"[-_.]+", "-", name).lower()


# ---------------------------------------------------------------- template

def test_packaged_template_equals_the_built_in_defaults():
    """The template is what users copy; it must not drift from Config()."""
    raw = yaml.safe_load(cfg_mod.template_text())
    assert cfg_mod.from_dict(raw, "template") == cfg_mod.Config()


def test_packaged_template_documents_every_key():
    """Equality alone would pass a template that omits a key (the default fills
    it in); every field must be written out where a user can see it."""
    raw = yaml.safe_load(cfg_mod.template_text())
    assert set(raw["db"]) == set(cfg_mod._DB_KEYS)
    for section, cls in cfg_mod._SECTIONS.items():
        fields = {f.name for f in dataclasses.fields(cls)}
        assert set(raw[section]) == fields, section


@pytest.mark.parametrize("docker", [False, True])
def test_rendered_config_loads_and_may_serve(docker):
    """`init-config` output is a config the server will start with."""
    text = cfg_mod.render_config(docker=docker)
    cfg = cfg_mod.from_dict(yaml.safe_load(text), "rendered")
    assert cfg.server.startup_error() is None
    assert len(cfg.server.internal_token) >= cfg_mod.MIN_TOKEN_LEN


def test_every_render_gets_its_own_token():
    tokens = {yaml.safe_load(cfg_mod.render_config())["server"]["internal_token"]
              for _ in range(3)}
    assert len(tokens) == 3


def test_docker_render_points_at_the_container_layout():
    cfg = cfg_mod.from_dict(yaml.safe_load(cfg_mod.render_config(docker=True)))
    o = cfg_mod.DOCKER_OVERRIDES
    assert (cfg.db_path, cfg.media_dir) == (o["path"], o["media_dir"])
    assert (cfg.server.host, cfg.telegram.server_url) == (o["host"], o["server_url"])
    # Everything else is the template's default, untouched.
    assert cfg.llm == cfg_mod.Config().llm and cfg.briefing == cfg_mod.Config().briefing


def test_render_refuses_a_template_missing_a_key(monkeypatch):
    """A template edit that drops a rewritten key must fail loudly, not emit a
    config that silently keeps the host value."""
    text = cfg_mod.template_text()
    monkeypatch.setattr(cfg_mod, "template_text",
                        lambda: re.sub(r"(?m)^\s*server_url:.*$", "", text))
    with pytest.raises(cfg_mod.ConfigError, match="server_url"):
        cfg_mod.render_config(docker=True)


# ------------------------------------------------------------------ loader

@pytest.mark.parametrize("body, needle", [
    ("telegram: {allowed_user_id: [1]}\n", "allowed_user_id"),   # the typo
    ("serverr: {port: 1}\n", "serverr"),
    ("db: {pth: x.db}\n", "pth"),
    ("- a\n- b\n", "mapping"),
])
def test_loader_refuses_what_it_does_not_know(tmp_path, body, needle):
    """A misspelled allowed_user_ids used to be ignored — an open bot."""
    p = tmp_path / "config.yaml"
    p.write_text(body)
    with pytest.raises(cfg_mod.ConfigError, match=needle):
        cfg_mod.load(str(p))


def test_an_explicit_config_path_must_exist(tmp_path):
    with pytest.raises(cfg_mod.ConfigError, match="not found"):
        cfg_mod.load(str(tmp_path / "missing.yaml"))


def test_an_unreadable_config_is_a_config_error(tmp_path):
    """A directory where the file should be is exactly what a bind mount of a
    missing source used to produce."""
    with pytest.raises(cfg_mod.ConfigError, match="cannot read"):
        cfg_mod.load(str(tmp_path))


def test_invalid_yaml_is_a_config_error(tmp_path):
    p = tmp_path / "config.yaml"
    p.write_text("server: {port: [\n")
    with pytest.raises(cfg_mod.ConfigError, match="not valid YAML"):
        cfg_mod.load(str(p))


def test_no_path_and_no_config_yaml_means_defaults(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert cfg_mod.load() == cfg_mod.Config()


def test_entry_points_exit_with_one_line_on_a_config_error(tmp_path):
    with pytest.raises(SystemExit, match="^config error: config file not found"):
        cfg_mod.load_for_cli(str(tmp_path / "nope.yaml"))


@pytest.mark.parametrize("args, path", [
    (["--config", "a.yaml"], "a.yaml"),
    (["--config=b.yaml"], "b.yaml"),
    (["c.yaml"], "c.yaml"),                 # the older bare-path form
    ([], None),
    (["--verbose"], None),
])
def test_config_path_forms(args, path):
    assert cfg_mod.config_path(args) == path


def test_split_config_arg_keeps_the_command_in_place():
    assert cfg_mod.split_config_arg(["note", "--config", "x.yaml", "hi"]) == \
        ("x.yaml", ["note", "hi"])
    assert cfg_mod.split_config_arg(["--config=y.yaml", "ask", "q"]) == \
        ("y.yaml", ["ask", "q"])
    with pytest.raises(cfg_mod.ConfigError):
        cfg_mod.split_config_arg(["ask", "--config"])


def test_open_store_brings_vectors_into_the_configured_space(tmp_path):
    """The one composition of connect + embedder reconcile (invariant 6) that
    server and CLI share."""
    cfg = cfg_mod.Config(db_path=str(tmp_path / "g.db"))
    con, embedder, n, _ = cfg_mod.open_store(cfg)
    assert isinstance(embedder, HashEmbedder) and n == 0
    assert db.get_meta(con, "embedder") == embedder.tag
    assert con.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    con.close()
    assert cfg_mod.open_store(cfg).reembedded == 0      # idempotent


# ---------------------------------------------------------------- the CLI

def test_init_config_writes_a_private_file_and_never_overwrites(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["relation-os", "init-config"]) == 0
    p = tmp_path / "config.yaml"
    assert stat.S_IMODE(p.stat().st_mode) == 0o600      # it holds the token
    first = p.read_text()
    assert cfg_mod.load(str(p)).server.startup_error() is None

    assert cli.main(["relation-os", "init-config"]) == 1
    assert p.read_text() == first                        # keys survive a re-run
    assert cli.main(["relation-os", "init-config", "--force"]) == 0
    assert p.read_text() != first                        # fresh token


def test_init_config_to_stdout_writes_no_file(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["relation-os", "init-config", "--docker", "-"]) == 0
    out = capsys.readouterr().out
    assert cfg_mod.from_dict(yaml.safe_load(out)).db_path == \
        cfg_mod.DOCKER_OVERRIDES["path"]
    assert list(tmp_path.iterdir()) == []


def test_graph_commands_use_the_configured_database(tmp_path, monkeypatch, capsys):
    """The CLI used to hard-code ./relation_os.db whatever the config said."""
    monkeypatch.chdir(tmp_path)
    store = tmp_path / "data" / "graph.db"
    store.parent.mkdir()
    conf = tmp_path / "my.yaml"
    conf.write_text(f"db: {{path: {store}}}\n")

    argv = ["relation-os", "--config", str(conf)]
    assert cli.main(argv + ["note", "person: Arjun; int: fountain pens"]) == 0
    assert cli.main(argv + ["ask", "pens"]) == 0
    assert "fountain pens" in capsys.readouterr().out
    assert store.exists()
    assert not (tmp_path / "relation_os.db").exists()


def test_an_unknown_command_creates_no_database(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    assert cli.main(["relation-os", "frobnicate"]) == 1
    assert "unknown command" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_help_succeeds_and_a_bare_call_prints_usage(capsys):
    assert cli.main(["relation-os", "--help"]) == 0
    assert "init-config" in capsys.readouterr().out
    assert cli.main(["relation-os"]) == 1


def test_serve_without_the_server_extra_names_the_extra(monkeypatch):
    monkeypatch.setitem(sys.modules, "fastapi", None)      # import -> not found
    monkeypatch.delitem(sys.modules, "relation_os.server", raising=False)
    with pytest.raises(SystemExit, match=r"\[server\] extra.*fastapi"):
        cli.main(["relation-os", "serve"])


def test_a_missing_module_of_our_own_is_not_blamed_on_an_extra(monkeypatch):
    monkeypatch.setitem(cli._PROGRAMS, "serve", ("no_such_module", "server"))
    with pytest.raises(ModuleNotFoundError):
        cli.main(["relation-os", "serve"])


def test_server_main_honors_an_explicit_missing_config(tmp_path):
    """It used to serve built-in defaults: an empty DB in the working dir."""
    from relation_os import server as server_mod
    with pytest.raises(SystemExit, match="config file not found"):
        server_mod.main(["--config", str(tmp_path / "missing.yaml")])


def test_core_install_runs_without_the_server_extra():
    """The bot and the CLI are stdlib + core deps: a client never needs FastAPI.
    A fresh interpreter, with the server stack made unimportable."""
    code = (
        "import sys\n"
        "for m in ('fastapi', 'uvicorn', 'starlette', 'pydantic', 'multipart'):\n"
        "    sys.modules[m] = None\n"
        "import relation_os.cli, relation_os.telegram_bot, relation_os.engine\n"
        "import relation_os.answer, relation_os.calibrate\n"
        "print('ok')\n"
    )
    r = subprocess.run([sys.executable, "-c", code], cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "ok"


def test_python_dash_m_is_the_command():
    r = subprocess.run([sys.executable, "-m", "relation_os", "--help"], cwd=ROOT,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    assert "relation-os" in r.stdout


# --------------------------------------------------------------- pyproject

def test_console_script_resolves_to_the_cli():
    target = _pyproject()["project"]["scripts"]["relation-os"]
    module, func = target.split(":")
    assert (module, func) == ("relation_os.cli", "main")
    assert callable(getattr(cli, func))


def test_the_template_ships_as_package_data():
    data = _pyproject()["tool"]["setuptools"]["package-data"]["relation_os"]
    assert cfg_mod.TEMPLATE in data
    assert (ROOT / "relation_os" / cfg_mod.TEMPLATE).is_file()


def test_server_extra_carries_everything_the_api_imports():
    """python-multipart is imported by FastAPI's Form/UploadFile, not by our
    code — the README's install line once left it out."""
    extra = {_dist_name(r) for r in
             _pyproject()["project"]["optional-dependencies"]["server"]}
    assert {"fastapi", "uvicorn", "python-multipart"} <= extra


def test_constraints_pin_every_declared_dependency():
    """The image builds against constraints.txt; a dependency added to
    pyproject without a pin would float in production."""
    project = _pyproject()["project"]
    declared = {_dist_name(r) for r in project["dependencies"]}
    declared |= {_dist_name(r) for r in project["optional-dependencies"]["server"]}
    pins = {}
    for line in (ROOT / "constraints.txt").read_text().splitlines():
        if line.strip() and not line.lstrip().startswith("#"):
            assert "==" in line, f"not an exact pin: {line}"
            pins[_dist_name(line)] = line
    assert declared <= set(pins), declared - set(pins)


# ------------------------------------------------------------------ docker

def _dockerfile() -> str:
    return (ROOT / "Dockerfile").read_text()


def _compose() -> dict:
    return yaml.safe_load((ROOT / "compose.yaml").read_text())


def _instruction(name: str) -> list[str]:
    """Last occurrence of an exec-form Dockerfile instruction, parsed."""
    line = [l for l in _dockerfile().splitlines() if l.startswith(name + " ")][-1]
    return yaml.safe_load(line[len(name) + 1:])


def test_image_runs_the_cli_as_a_non_root_user():
    assert _instruction("ENTRYPOINT") == ["relation-os"]
    users = [l.split()[1] for l in _dockerfile().splitlines() if l.startswith("USER ")]
    assert users and users[-1] not in ("root", "0")


def test_compose_mounts_the_config_where_the_image_reads_it():
    cmd = _instruction("CMD")
    conf_path = cmd[cmd.index("--config") + 1]
    for name, svc in _compose()["services"].items():
        mounts = [m for m in svc["volumes"] if isinstance(m, dict)]
        conf = [m for m in mounts if m["target"] == conf_path]
        assert conf, name
        m = conf[0]
        assert m["read_only"] is True
        # A missing config.yaml must fail the start, not become a directory.
        assert m["bind"]["create_host_path"] is False
        assert svc["command"][svc["command"].index("--config") + 1] == conf_path


def test_compose_layout_matches_the_docker_config():
    """`init-config --docker` and compose.yaml describe one deployment."""
    services = _compose()["services"]
    o = cfg_mod.DOCKER_OVERRIDES
    data = [v.split(":")[1] for v in services["server"]["volumes"] if isinstance(v, str)]
    assert data == ["/data"] and _instruction("VOLUME") == ["/data"]
    assert o["path"].startswith("/data/") and o["media_dir"].startswith("/data/")
    # The bot speaks HTTP to the server service; it never opens the database.
    assert not [v for v in services["bot"]["volumes"] if isinstance(v, str)]
    assert services["bot"]["depends_on"]["server"]["condition"] == "service_healthy"
    host, port = o["server_url"].removeprefix("http://").split(":")
    assert host == "server" and int(port) == cfg_mod.ServerConfig().port
    assert f":{port}/health" in " ".join(services["server"]["healthcheck"]["test"])
    # Published on the config's port, so the phone app reaches it; the bot,
    # which serves nothing, publishes nothing.
    assert services["server"]["ports"] == [f"{port}:{port}"]
    assert "ports" not in services["bot"]


def test_build_context_is_an_allow_list_and_covers_every_copy():
    """config.yaml, *.db and media/ can never reach an image, whatever they
    are called — and the Dockerfile copies nothing the context leaves out."""
    lines = [l.strip() for l in (ROOT / ".dockerignore").read_text().splitlines()
             if l.strip() and not l.startswith("#")]
    assert lines[0] == "*"
    allowed = {l[1:].rstrip("/") for l in lines if l.startswith("!")}
    assert "config.yaml" not in allowed
    copied = set()
    for l in _dockerfile().splitlines():
        if l.startswith("COPY ") and "--from" not in l:
            copied.update(p.rstrip("/").removeprefix("./") for p in l.split()[1:-1])
    assert copied and copied <= allowed, copied - allowed
    for path in allowed:
        assert (ROOT / path).exists(), path


def test_the_mini_app_ships_as_package_data():
    """The page is served from the installed package (miniapp.STATIC_DIR): a
    wheel without it would serve a 404 behind the bot's menu button."""
    from relation_os import miniapp
    data = _pyproject()["tool"]["setuptools"]["package-data"]["relation_os"]
    assert "webapp/*" in data
    shipped = {p.name for p in miniapp.STATIC_DIR.iterdir()}
    assert {"index.html", "app.js", "app.css"} <= shipped
    assert miniapp.STATIC_DIR.parent == ROOT / "relation_os"
