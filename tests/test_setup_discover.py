"""gulliver discover and gulliver setup: nothing lost, nothing secret written."""

from __future__ import annotations

import json
import sqlite3

import duckdb
import pytest

from gulliver import discover, setup_agents
from gulliver.cli import main
from gulliver.config import ConfigError, load_settings, tomllib

UVX = {"which": lambda _name: "/usr/bin/uvx"}


@pytest.fixture
def project(tmp_path, monkeypatch, state):
    home, root = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    root.mkdir()
    monkeypatch.chdir(root)
    for key in ("CODEX_HOME", "COPILOT_HOME", "DBT_PROFILES_DIR", "DATABASE_URL", "PGHOST", "PGDATABASE"):
        monkeypatch.delenv(key, raising=False)
    return home, root


def _find(project, env=None):
    home, root = project
    return {f["name"]: f for f in discover.find(root, env or {}, home)}


# -- discover ------------------------------------------------------------------------------------------------------
def test_dsn_password_is_never_returned(project):
    found = _find(project, {"DATABASE_URL": "postgresql+psycopg2://app:s3cr%40t@db.example:6432/shop?sslmode=require"})
    item = found["database"]
    assert item["params"] == {"dsn": "postgresql://app@db.example:6432/shop?sslmode=require"}
    assert item["set_env"] == "PGPASSWORD"
    assert "s3cr" not in json.dumps(found)


def test_secret_in_a_dsn_parameter_is_removed():
    clean, removed = discover.safe_dsn("postgresql://u@h/d?password=abc&sslmode=require")
    assert clean == "postgresql://u@h/d?sslmode=require" and removed


def test_a_libpq_string_is_not_shown_as_a_file(project):
    assert _find(project, {"DATABASE_URL": "host=h dbname=d password=pw"}) == {}


def test_dotenv_and_mysql_metadata_preview(project):
    (project[1] / ".env").write_text('# c\nexport DATABASE_URL="mysql://u:pw@h/db" # x\nPGHOST=localhost\nPGDATABASE=a\n')
    found = _find(project)
    assert found["database"]["supported"] is True and found["database"]["engine"] == "mysql"
    assert found["database"]["set_env"] == "MYSQL_PASSWORD"
    assert "Metadata-only" in found["database"]["note"]
    assert found["postgres"]["params"]["dsn"] == "postgresql://localhost:5432/a"
    assert "pw" not in json.dumps(found)
    toml = discover.to_toml(list(found.values()))
    assert "mysql" in toml and "MYSQL_PASSWORD" in toml
    assert "pw" not in toml and 'password =' not in toml


DBT = """
shop:            # the project
  target: dev
  outputs:
    dev:
      type: postgres
      host: "{{ env_var('DB_HOST', 'localhost') }}"
      user: ana
      password: "hunter2#x"
      port: 5433
      dbname: shop
    prod:
      type: snowflake
      account: ab123
      user: "{{ env_var('SF_USER') }}"
      password: hunter2
      warehouse: xs
      threads: 4
lake:
  outputs:
    dev: {type: duckdb}
    only:
      type: databricks
      host: h
"""


def test_dbt_profiles(project):
    (project[0] / ".dbt").mkdir()
    (project[0] / ".dbt" / "profiles.yml").write_text(DBT)
    found = _find(project, {"SF_USER": "BOT"})
    assert found["shop_dev"]["params"]["dsn"] == "postgresql://ana@localhost:5433/shop"
    assert found["shop_dev"]["set_env"] == "PGPASSWORD"
    assert found["shop_prod"]["params"] == {"account": "ab123", "user": "BOT", "warehouse": "xs"}
    assert any(f["engine"] == "databricks" and not f["supported"] for f in found.values())
    assert "hunter2" not in json.dumps(found) + discover.to_toml(list(found.values()))


def test_files_are_recognised_by_content(project):
    root = project[1]
    (root / "data").mkdir()
    duckdb.connect(str(root / "data" / "shop.db")).close()
    (root / "junk.duckdb").write_text("not a database")
    (root / "node_modules").mkdir()
    duckdb.connect(str(root / "node_modules" / "x.duckdb")).close()
    con = sqlite3.connect(root / "app.sqlite")
    con.execute("create table t (a)")
    con.commit()
    con.close()
    assert discover.sniff(root / "app.sqlite") == "sqlite"
    found = _find(project)
    assert found["shop"]["engine"] == "duckdb"
    assert "junk" not in found and "x" not in found


def test_write_makes_a_config_that_loads_and_never_overwrites(project, capsys):
    root = project[1]
    con = duckdb.connect(str(root / "we'ird.duckdb"))
    con.execute("create table t as select 1 as a")
    con.close()
    first = discover.discover(write=True, test=True, root=root, env={}, home=project[0])
    assert first["status"] == "ok" and first["found"][0]["test"] == {"ok": True, "tables": 1}
    settings = load_settings(config_path=root / "gulliver.toml")
    assert settings.connections["we_ird"].params["path"] == str(root / "we'ird.duckdb")
    before = (root / "gulliver.toml").read_bytes()
    again = discover.discover(write=True, root=root, env={}, home=project[0])
    assert again["status"] == "error" and "exists already" in again["error"]
    assert (root / "gulliver.toml").read_bytes() == before


def test_nothing_found_says_what_to_do(project):
    res = discover.discover(root=project[1], env={}, home=project[0])
    assert res["found"] == [] and "--dsn" in res["next_step"] and "toml" not in res


# -- setup ---------------------------------------------------------------------------------------------------------
@pytest.fixture
def configured(project):
    (project[1] / "gulliver.toml").write_text('[connections.pg]\ndsn = "postgresql://a@h/d"\n')
    return load_settings()


def _setup(project, settings, *agents, **kw):
    return setup_agents.setup(settings, list(agents), home=project[0], project=project[1], **UVX, **kw)


def test_setup_keeps_other_servers_and_makes_a_backup(project, configured):
    file = project[0] / ".cursor" / "mcp.json"
    file.parent.mkdir()
    old = '{"mcpServers": {"other": {"command": "x"}}, "theme": "é"}'
    file.write_text(old, encoding="utf-8")
    res = _setup(project, configured, "cursor")
    data = json.loads(file.read_text(encoding="utf-8"))
    assert data["mcpServers"]["other"] == {"command": "x"} and data["theme"] == "é"
    assert data["mcpServers"]["gulliver"] == {
        "command": "uvx", "args": ["gulliver-mcp[postgres]", "--config", str(project[1] / "gulliver.toml")]}
    assert (project[0] / ".cursor" / "mcp.json.gulliver.bak").read_text(encoding="utf-8") == old
    assert res["set_env"] == ["PGPASSWORD"] and res["status"] == "ok"
    assert _setup(project, configured, "cursor")["agents"][0]["result"] == "already there"


def test_setup_codex_toml(project, configured):
    file = project[0] / ".codex" / "config.toml"
    file.parent.mkdir()
    file.write_text('# mine\nmodel = "x"\n[mcp_servers.other]\ncommand = "y"')
    _setup(project, configured, "codex")
    text = file.read_text()
    data = tomllib.loads(text)
    assert text.startswith("# mine") and data["model"] == "x" and data["mcp_servers"]["other"] == {"command": "y"}
    assert data["mcp_servers"]["gulliver"]["env_vars"] == ["PGPASSWORD"]
    assert _setup(project, configured, "codex")["agents"][0]["result"] == "already there"


@pytest.mark.parametrize("old", ['{ // a comment\n "mcpServers": {} }', "[1]", '{"mcpServers": []}',
                                 '{"mcpServers": {"gulliver": {"command": "mine"}}}'])
def test_setup_leaves_files_it_cannot_change_safely(project, configured, old):
    file = project[0] / ".gemini" / "settings.json"
    file.parent.mkdir()
    file.write_text(old)
    res = _setup(project, configured, "gemini")
    assert res["status"] == "warn" and res["agents"][0]["result"] == "not changed"
    assert file.read_text() == old and '"gulliver"' in res["agents"][0]["snippet"]


def test_setup_force_replaces_only_gulliver(project, configured):
    file = project[1] / ".mcp.json"
    file.write_text('{"mcpServers": {"gulliver": {"command": "old"}, "b": {}}}')
    assert _setup(project, configured, "claude-code", force=True)["agents"][0]["result"] == "replaced"
    data = json.loads(file.read_text())["mcpServers"]
    assert data["gulliver"]["type"] == "stdio" and data["b"] == {}


def test_every_agent_has_an_entry_that_starts_the_server(project, configured):
    res = _setup(project, configured, *setup_agents.AGENTS, dry_run=True)
    assert len(res["agents"]) == len(setup_agents.AGENTS)
    for item in res["agents"]:
        assert "gulliver-mcp[postgres]" in item["snippet"] and item["result"] == "shown only"
    assert not (project[1] / ".mcp.json").exists() and not list(project[0].iterdir())


def test_all_means_the_detected_ones(project, configured):
    (project[0] / ".cursor").mkdir()
    (project[0] / ".config" / "zed").mkdir(parents=True)
    res = setup_agents.setup(configured, every=True, home=project[0], project=project[1], **UVX)
    assert {a["agent"]: a["result"] for a in res["agents"]} == {"cursor": "added", "zed": "add this yourself"}
    listed = setup_agents.setup(configured, home=project[0], project=project[1])
    assert [a["agent"] for a in listed["agents"] if a["detected"]] == ["cursor", "zed"]


def test_setup_refuses_a_password_and_an_empty_config(project):
    with pytest.raises(ConfigError, match="password"):
        setup_agents.server_command(load_settings(), dsn="postgresql://a:pw@h/d")
    with pytest.raises(ConfigError, match="password"):
        setup_agents.server_command(load_settings(), dsn="host=h password=pw")
    with pytest.raises(ConfigError, match="discover"):
        setup_agents.server_command(load_settings())
    assert "Unknown agent" in _setup(project, load_settings(), "nope")["error"]


def test_cli(project, monkeypatch, capsys):
    monkeypatch.setattr("pathlib.Path.home", lambda: project[0])
    duckdb.connect(str(project[1] / "a.duckdb")).close()
    assert main(["discover", "--write"]) == 0
    assert "Wrote" in capsys.readouterr().out
    assert main(["setup", "vscode", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["agents"][0]["result"] == "added"
    assert "gulliver" in json.loads((project[1] / ".vscode" / "mcp.json").read_text())["servers"]


def test_empty_config_tells_the_agent(project):
    from gulliver import core

    assert "discover" in core.status(load_settings())["next_step"]
    assert "discover" in core.inspect(load_settings())["next_step"]


def test_dotenv_unsupported_scheme(project):
    found = _find(project, {"DATABASE_URL": "oracle://u:pw@h/db"})
    assert found["database"]["supported"] is False
    assert "pw" not in json.dumps(found)
