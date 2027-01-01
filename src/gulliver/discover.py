"""`gulliver discover`: find the databases this machine and project already use, and write a gulliver.toml for them.

Looks at environment variables, a .env file in the project, dbt's profiles.yml, and database files in the project
folder. Nothing is connected to unless --test is given. Passwords are never printed and never written: the result
says which environment variable the engine reads instead.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

from .config import ConfigError, Connection, connection_from_dsn, is_sqlite_file, load_settings

_DSN_VARS = ("DATABASE_URL", "POSTGRES_URL", "POSTGRES_DSN", "PG_URL", "PG_DSN", "CLICKHOUSE_URL", "DUCKDB_PATH",
             "SQLITE_PATH")
_SKIP_DIRS = {"node_modules", "venv", "env", "site-packages", "dist", "build", "target", "__pycache__"}
_SUFFIXES = (".duckdb", ".ddb", ".db", ".sqlite", ".sqlite3")
_MAX_FILES = 20
_MAX_DEPTH = 3
_SECRET_PARAM = re.compile(r"pass|secret|token|key|credential", re.I)
LOGIN_ENV = {"postgres": "PGPASSWORD", "snowflake": "SNOWFLAKE_PASSWORD", "clickhouse": "CLICKHOUSE_PASSWORD",
             "mysql": "MYSQL_PASSWORD"}


class Found(dict):
    """One candidate: name, engine, params (safe to print and write), source, and what the human still has to do."""


def safe_dsn(dsn: str) -> tuple[str, bool]:
    """The DSN without its password or tokens, and whether there was one."""
    parts = urlsplit(dsn)
    query = parse_qsl(parts.query, keep_blank_values=True)
    kept = [(k, v) for k, v in query if not _SECRET_PARAM.search(k)]
    removed = len(kept) != len(query)
    netloc = parts.netloc
    if parts.password is not None:
        host = netloc.rsplit("@", 1)[1]
        netloc = (quote(unquote(parts.username), safe="") + "@" if parts.username else "") + host
        removed = True
    return urlunsplit((parts.scheme, netloc, parts.path, urlencode(kept), "")), removed


def _from_dsn(dsn: str, name: str, source: str) -> Found | None:
    dsn = dsn.strip()
    if "://" not in dsn and not os.path.isfile(dsn):     # may be `host=... password=...`: never show that
        return None
    scheme = dsn.split("://", 1)[0].lower() if "://" in dsn else ""
    if "+" in scheme:       # SQLAlchemy: postgresql+psycopg2://
        dsn = scheme.split("+", 1)[0] + dsn[len(scheme):]
    try:
        clean, cut = safe_dsn(dsn) if "://" in dsn else (dsn, False)
        conn = connection_from_dsn(clean, name)
    except (ConfigError, ValueError):
        return Found(name=name, engine=scheme.split("+", 1)[0] or "unknown", source=source, supported=False,
                     note="Gulliver has no engine for this one.") if scheme else None
    if conn.engine == "duckdb" and conn.params.get("path") == ":memory:":
        return None
    out = Found(name=name, engine=conn.engine, params=dict(conn.params), source=source, supported=True)
    if conn.engine == "mysql":
        out["note"] = "Metadata-only preview; query execution and estimates are unavailable."
    if cut and conn.engine in LOGIN_ENV:
        out["set_env"] = LOGIN_ENV[conn.engine]
    return out


def _from_env(env: Mapping[str, str], source: str) -> Iterator[Found]:
    for var in _DSN_VARS:
        if env.get(var):
            found = _from_dsn(env[var], _slug(var.lower().removesuffix("_url").removesuffix("_dsn")
                                              .removesuffix("_path")), f"{source} {var}")
            if found:
                yield found
    if env.get("PGHOST") or env.get("PGDATABASE"):
        user, host = env.get("PGUSER", ""), env.get("PGHOST") or "localhost"
        if not host.startswith("/"):
            dsn = (f"postgresql://{quote(user, safe='') + '@' if user else ''}{host}:{env.get('PGPORT') or 5432}/"
                   f"{quote(env.get('PGDATABASE') or user, safe='')}")
            found = _from_dsn(dsn, "postgres", f"{source} PGHOST/PGDATABASE")
            if found:
                yield found
    if env.get("SNOWFLAKE_ACCOUNT"):
        params = {k: env[f"SNOWFLAKE_{k.upper()}"] for k in ("account", "user", "warehouse", "database", "schema",
                                                             "role") if env.get(f"SNOWFLAKE_{k.upper()}")}
        yield Found(name="snowflake", engine="snowflake", params=params, source=f"{source} SNOWFLAKE_ACCOUNT",
                    supported=True, set_env="SNOWFLAKE_PASSWORD")
    project = env.get("BIGQUERY_PROJECT") or env.get("GOOGLE_CLOUD_PROJECT")
    if project:
        yield Found(name="bigquery", engine="bigquery", params={"project": project}, source=f"{source} Google project",
                    supported=True)
    if env.get("CLICKHOUSE_HOST") and not env.get("CLICKHOUSE_URL"):
        params = {k: env[f"CLICKHOUSE_{k.upper()}"] for k in ("host", "user", "database")
                  if env.get(f"CLICKHOUSE_{k.upper()}")}
        yield Found(name="clickhouse", engine="clickhouse", params=params, source=f"{source} CLICKHOUSE_HOST",
                    supported=True, set_env="CLICKHOUSE_PASSWORD")


def read_env_file(path: Path) -> dict[str, str]:
    """KEY=value lines; quotes and a leading `export` are allowed. Values are never expanded."""
    out: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return out
    for line in text.splitlines():
        match = re.match(r"\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$", line)
        if not match:
            continue
        value = match.group(2)
        if value[:1] in ("'", '"') and value[1:].find(value[0]) >= 0:
            value = value[1:value.index(value[0], 1)]
        else:
            value = re.split(r"\s+#", value, maxsplit=1)[0]
        out[match.group(1)] = value
    return out


def read_simple_yaml(text: str) -> dict[str, Any]:
    """The part of YAML that dbt profiles use: nested mappings with plain or quoted scalars. Lists, anchors and
    block text are skipped, not guessed."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for raw in text.splitlines():
        if not raw.strip() or raw.lstrip().startswith(("#", "-")):
            continue
        match = re.match(r"""^( *)("[^"]*"|'[^']*'|[^\s:#][^:]*?)\s*:(?:\s+(.*?))?\s*$""", raw)
        if not match:
            continue
        indent, key, value = len(match.group(1)), match.group(2).strip("'\""), match.group(3) or ""
        while stack[-1][0] >= indent:
            stack.pop()
        if value[:1] in ("'", '"') and value.find(value[0], 1) > 0:
            value = value[1:value.rindex(value[0])]
        else:
            value = re.split(r"(?:^|\s+)#", value, maxsplit=1)[0].strip()
        if value:
            stack[-1][1][key] = value
        else:
            child: dict[str, Any] = {}
            stack[-1][1][key] = child
            stack.append((indent, child))
    return root


_ENV_VAR = re.compile(r"\{\{\s*env_var\(\s*['\"](\w+)['\"]\s*(?:,\s*['\"]([^'\"]*)['\"]\s*)?\)\s*(?:\|[^}]*)?\}\}")


def _from_dbt(path: Path, env: Mapping[str, str]) -> Iterator[Found]:
    try:
        profiles = read_simple_yaml(path.read_text(encoding="utf-8-sig", errors="replace"))
    except OSError:
        return
    for profile, body in profiles.items():
        outputs = body.get("outputs") if isinstance(body, dict) else None
        for target, conf in outputs.items() if isinstance(outputs, dict) else ():
            if not isinstance(conf, dict) or not conf.get("type"):
                continue

            def get(*keys: str, conf: dict[str, Any] = conf) -> str | None:
                for key in keys:
                    if isinstance(conf.get(key), str):
                        value = _ENV_VAR.sub(lambda m: env.get(m.group(1), m.group(2) or ""), conf[key])
                        if value and "{{" not in value:
                            return value
                return None

            engine = str(conf["type"]).lower()
            name = _slug(profile if len(outputs) == 1 else f"{profile}_{target}")
            found = Found(name=name, engine=engine, source=f"dbt {path} ({profile}.{target})", supported=True)
            if engine in ("postgres", "alloydb"):
                user, database = get("user"), get("dbname", "database")
                found["engine"] = "postgres"
                found["params"] = {"dsn": f"postgresql://{quote(user, safe='') + '@' if user else ''}"
                                          f"{get('host') or 'localhost'}:{get('port') or 5432}/"
                                          f"{quote(database or '', safe='')}"}
                if get("password", "pass"):
                    found["set_env"] = "PGPASSWORD"
            elif engine in ("duckdb", "sqlite"):
                file = get("path")
                if not file or file == ":memory:" or "://" in file or file.startswith("md:"):
                    continue
                # dbt resolves a relative path from the project, which is where discover runs
                found["engine"] = "sqlite" if is_sqlite_file(file) else "duckdb"
                found["params"] = {"path": os.path.abspath(os.path.expanduser(file))}
            elif engine == "bigquery":
                params = {"project": get("project", "database"), "dataset": get("dataset", "schema"),
                          "location": get("location")}
                found["params"] = {k: v for k, v in params.items() if v}
            elif engine == "snowflake":
                params = {k: get(k) for k in ("account", "user", "warehouse", "database", "schema", "role")}
                found["params"] = {k: v for k, v in params.items() if v}
                found["set_env"] = "SNOWFLAKE_PASSWORD"
            elif engine == "clickhouse":
                params = {"host": get("host"), "port": int(p) if (p := get("port") or "").isdigit() else None,
                          "user": get("user"), "database": get("schema")}
                found["params"] = {k: v for k, v in params.items() if v}
                found["set_env"] = "CLICKHOUSE_PASSWORD"
            else:
                found.update(supported=False, note="Gulliver has no engine for this one.")
            yield found


def sniff(path: Path) -> str | None:
    """duckdb or sqlite, from the first bytes of the file; the extension alone says nothing."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    if is_sqlite_file(path):
        return "sqlite"
    return "duckdb" if head[8:12] == b"DUCK" else None


def _files(root: Path) -> Iterator[Found]:
    from .engines import ENGINES

    count = 0
    for folder, dirs, names in os.walk(root):
        depth = len(Path(folder).relative_to(root).parts)
        dirs[:] = sorted(d for d in dirs if depth < _MAX_DEPTH and not d.startswith(".") and d not in _SKIP_DIRS)
        for file in sorted(names):
            if not file.lower().endswith(_SUFFIXES):
                continue
            path = Path(folder) / file
            engine = sniff(path)
            if engine not in ENGINES:
                continue
            yield Found(name=_slug(path.stem), engine=engine, params={"path": str(path.resolve())},
                        source=f"file {path.relative_to(root)}", supported=True)
            count += 1
            if count >= _MAX_FILES:
                return


def _slug(text: str) -> str:
    return re.sub(r"[^a-z0-9_]+", "_", text.lower()).strip("_") or "db"


def find(root: Path | None = None, env: Mapping[str, str] | None = None, home: Path | None = None) -> list[Found]:
    root = root or Path.cwd()
    env = os.environ if env is None else env
    home = home or Path.home()
    found = list(_from_env(env, "environment"))
    dotenv = read_env_file(root / ".env") if (root / ".env").is_file() else {}
    found += _from_env(dotenv, ".env")
    folders = [Path(env["DBT_PROFILES_DIR"])] if env.get("DBT_PROFILES_DIR") else [root, home / ".dbt"]
    for folder in folders:
        if (folder / "profiles.yml").is_file():
            found += _from_dbt(folder / "profiles.yml", {**dotenv, **env})
    found += _files(root)
    out: list[Found] = []
    seen: set[str] = set()
    names: set[str] = set()
    for item in found:
        params = item.get("params") or {}
        key = json.dumps([item["engine"], os.path.realpath(params["path"]) if "path" in params else params],
                         sort_keys=True) if params else f"{item['source']}"
        if key in seen:
            continue
        seen.add(key)
        base, n = item["name"], 2
        while item["name"] in names:
            item["name"] = f"{base}_{n}"
            n += 1
        names.add(item["name"])
        out.append(item)
    return out


def to_toml(found: list[Found]) -> str:
    usable = [f for f in found if f.get("supported")]
    lines = ["# Written by `gulliver discover`. No passwords in here: engines read them from the environment.",
             f"default_connection = {_toml(usable[0]['name'])}", ""]
    for item in usable:
        lines.append(f"[connections.{item['name']}]   # {_comment(item['source'])}")
        lines.append(f"engine = {_toml(item['engine'])}")
        lines += [f"{k} = {_toml(v)}" for k, v in item["params"].items()]
        if item.get("set_env"):
            lines.append(f"# password: set {item['set_env']} in the environment of the agent")
        lines.append("")
    lines += ["[budget]", "max_query_usd = 1.00        # hard stop for one query",
              "approval_over_usd = 0.25    # above this a human approves", "day_usd = 10.00", ""]
    return "\n".join(lines)


def _toml(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


def _comment(text: str) -> str:
    return re.sub(r"[\x00-\x1f\x7f]", " ", text)


def _test(item: Found) -> dict[str, Any]:
    from .engines import EngineError, get_engine

    try:
        engine = get_engine(Connection(item["name"], item["engine"], item["params"]), read_only=True)
        try:
            return {"ok": True, "tables": len(engine.list_tables(limit=200))}
        finally:
            engine.close()
    except (EngineError, ConfigError) as exc:
        return {"ok": False, "error": str(exc)[:300]}


def discover(write: bool = False, test: bool = False, root: Path | None = None,
             env: Mapping[str, str] | None = None, home: Path | None = None) -> dict[str, Any]:
    root = root or Path.cwd()
    found = find(root, env, home)
    usable = [f for f in found if f.get("supported")]
    if test:
        for item in usable:
            item["test"] = _test(item)
    out: dict[str, Any] = {"status": "ok", "found": [dict(f) for f in found]}
    path = root / "gulliver.toml"
    if not usable:
        out["next_step"] = ("No database found. Point Gulliver at one with --dsn, or try the demo: gulliver demo.")
        return out
    out["toml"] = to_toml(found)
    if not write:
        out["next_step"] = ("Check the list, then run gulliver discover --write." if not path.exists() else
                            "gulliver.toml exists already; copy the sections you want from `toml` into it.")
        return out
    try:
        with path.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(out["toml"])
    except FileExistsError:
        return {**out, "status": "error", "error": f"{path} exists already and was not changed.",
                "next_step": "Copy the sections you want from `toml` into it."}
    except OSError as exc:
        return {**out, "status": "error", "error": f"could not write {path}: {exc.strerror or exc}",
                "next_step": "Run it in a folder you can write to."}
    load_settings(config_path=path)     # what was just written must be a config Gulliver accepts
    out["written"] = str(path)
    out["next_step"] = "Next: gulliver setup, to add Gulliver to your agent."
    return out


def render_text(result: dict[str, Any]) -> str:
    lines = []
    for item in result.get("found") or []:
        lines.append(f"{item['name']:24} {item['engine']:11} {item['source']}")
        if not item.get("supported"):
            lines.append(f"{'':24} {item['note']}")
        if item.get("set_env"):
            lines.append(f"{'':24} set {item['set_env']} (Gulliver never stores the password)")
        test = item.get("test")
        if test:
            lines.append(f"{'':24} " + (f"connected, {test['tables']} table(s)" if test["ok"] else
                                        f"could not connect: {test['error']}"))
    if result.get("written"):
        lines.append(f"\nWrote {result['written']}")
    elif result.get("toml"):
        lines.append("\n" + result["toml"])
    if result.get("error"):
        lines.append(f"error: {result['error']}")
    lines.append(f"next: {result['next_step']}")
    return "\n".join(lines)
