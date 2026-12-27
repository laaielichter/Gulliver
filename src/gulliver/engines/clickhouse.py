"""ClickHouse (self-hosted or Cloud) via clickhouse-connect, over HTTP.

Connection params (or a DSN: clickhouse://user@host:8123/database?secure=true):
  host, port         port defaults to 8123, or 8443 with secure = true
  user, database     default "default"
  secure             HTTPS
  usd_per_hour       what an hour of your ClickHouse Cloud service costs (optional). With it the money budget
                     applies to predicted runtime; without it the server is free and bytes and time are the budget.

Put the password in CLICKHOUSE_PASSWORD, never in gulliver.toml.

ClickHouse differs from the other engines in three ways that matter here:
  - `readonly` does not stop file(), url(), s3() or remote(): the parser refuses every table function that is not
    known to be harmless (security.py), and a SETTINGS clause, which could lift the limits below.
  - it has no TABLESAMPLE for ordinary tables. Rows (or blocks of 8,192 rows) are picked by a hash of their
    position in the table, so a sample repeats for the same seed until parts merge.
  - an outer join fills missing values with defaults (0, '') instead of NULL. Your queries keep that; the queries
    Gulliver writes itself (diff, check, verify-answer) run with join_use_nulls = 1 (and cast_keep_nullable = 1).
"""

from __future__ import annotations

import os
import secrets
import threading
import time
from typing import Any

import sqlglot
from sqlglot import exp

from ..config import Connection
from ..identifiers import parse_table_ref
from .base import HEURISTIC, Engine, EngineError, Estimate, ExecResult, MissingDriver, TableInfo

GRANULE = 8192            # rows per index granule (the default index_granularity)
BUCKETS = 1_000_000
RESPONSE_BUFFER = 1024 * 1024      # a result up to this size is sent when the query is done, with its final counters


def _text(value: str) -> str:
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


class ClickHouseEngine(Engine):
    name = "clickhouse"
    dialect = "clickhouse"

    def __init__(self, connection: Connection, read_only: bool = True, _client: Any = None):
        super().__init__(connection, read_only)
        price = self.params.get("usd_per_hour")
        self.usd_per_hour = float(price) if price else None
        self.billed = self.usd_per_hour is not None
        self.database = str(self.params.get("database") or "default")
        self._query_id: str | None = None
        self._kinds: dict[str, str | None] = {}
        self._lock = threading.Lock()
        self.client = _client if _client is not None else self._connect()

    def _connect(self) -> Any:
        try:
            import clickhouse_connect
        except ImportError as exc:
            raise MissingDriver("ClickHouse needs clickhouse-connect: pip install 'gulliver-mcp[clickhouse]'") from exc
        secure = str(self.params.get("secure", "")).lower() in ("1", "true", "yes")
        try:
            return clickhouse_connect.get_client(
                host=str(self.params.get("host") or "localhost"),
                port=int(self.params.get("port") or (8443 if secure else 8123)),
                username=str(self.params.get("user") or "default"),
                password=str(self.params.get("password") or os.environ.get("CLICKHOUSE_PASSWORD") or ""),
                database=self.database, secure=secure, autogenerate_session_id=False)
        except Exception as exc:
            raise EngineError(f"Could not connect to ClickHouse: {_first_line(exc)}") from exc

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:  # pragma: no cover
            pass

    def _settings(self, timeout_s: float | None = None) -> dict[str, Any]:
        settings: dict[str, Any] = {"readonly": 2 if self.read_only else 0}   # 2: read, and set the limits below
        if timeout_s:
            settings["max_execution_time"] = max(1, int(timeout_s))
            settings["timeout_overflow_mode"] = "throw"
        if self.own_sql:
            settings["join_use_nulls"] = 1
            settings["cast_keep_nullable"] = 1
        return settings

    def _rows(self, sql: str) -> list[tuple]:
        try:
            return [tuple(r) for r in self.client.query(sql, settings=self._settings(60)).result_rows]
        except Exception as exc:
            raise EngineError(_first_line(exc)) from exc

    # -- metadata ------------------------------------------------------------------
    _TABLES = ("SELECT database, name, engine, partition_key, sorting_key, total_rows, total_bytes, "
               "total_bytes_uncompressed FROM system.tables WHERE ")

    def _info(self, row: tuple, ref: str | None = None) -> TableInfo:
        database, name, kind, partition, sorting, rows, size, raw = row
        full = name if database == self.database else f"{database}.{name}"
        self._kinds[(ref or full).lower()] = kind
        info = TableInfo(name=ref or full, rows=rows, bytes=raw or size, kind="view" if "View" in kind else "table",
                         partitioned_by=_partition_column(partition), clustered_by=sorting or None)
        if raw:
            info.notes.append("bytes are uncompressed (what a query reads); ClickHouse stores fewer")
        if partition and info.partitioned_by != partition:
            info.notes.append(f"partition key: {partition}")
        return info

    def list_tables(self, limit: int = 50) -> list[TableInfo]:
        rows = self._rows(self._TABLES + "database NOT IN ('system', 'INFORMATION_SCHEMA', 'information_schema') "
                          "AND NOT is_temporary ORDER BY ifNull(total_bytes, 0) DESC, name LIMIT " + str(int(limit)))
        return [self._info(r) for r in rows]

    def _split(self, ref: str) -> tuple[str, str] | None:
        parsed = parse_table_ref(ref, "clickhouse")
        if parsed is None or parsed.is_function:
            return None
        catalog, database, name = parsed.parts()
        return None if catalog else (database or self.database, name)

    def table_info(self, ref: str) -> TableInfo | None:
        names = self._split(ref)
        if names is None:
            return None
        rows = self._rows(self._TABLES + f"database = {_text(names[0])} AND name = {_text(names[1])}")
        if not rows:
            return None
        info = self._info(rows[0], ref)
        info.columns = [{"name": c, "type": t} for c, t in self._columns(*names)]
        return info

    def _columns(self, database: str, table: str) -> list[tuple]:
        return self._rows(f"SELECT name, type FROM system.columns WHERE database = {_text(database)} "
                          f"AND table = {_text(table)} ORDER BY position")

    def _is_merge_tree(self, ref: str) -> bool:
        key = ref.lower()
        if key not in self._kinds:
            self.table_info(ref)
        kind = self._kinds.get(key) or ""
        return kind.endswith("MergeTree")

    # -- estimation ----------------------------------------------------------------
    def estimate(self, sql: str) -> Estimate:
        """EXPLAIN ESTIMATE: the rows left after partitions and the primary index, times the size of the columns the
        query names. The output rows are not in there: rehearse to learn those."""
        parts = self._rows(f"EXPLAIN ESTIMATE {sql}")    # also fails here on an unknown table or column
        total, notes = 0, []
        named = _named_columns(sql)
        for database, table, _, rows, _ in parts:
            size = self._read_bytes(str(database), str(table), int(rows), named)
            if size is None:
                notes.append(f"{database}.{table}: size unknown")
            total += size or 0
        if not parts:
            notes.append("ClickHouse reads no table data for this, or the table is not a MergeTree table")
        if self.billed:
            notes.append("ClickHouse Cloud bills time, not bytes: rehearse to predict the money")
        return Estimate(bytes=total if parts else None, rows=None, cost_usd=None if self.billed else 0.0,
                        accuracy=HEURISTIC, source="clickhouse EXPLAIN ESTIMATE and column sizes", notes=notes)

    def _read_bytes(self, database: str, table: str, rows: int, named: set[str] | None) -> int | None:
        where = f"database = {_text(database)} AND table = {_text(table)}"
        meta = self._rows("SELECT total_rows, ifNull(total_bytes_uncompressed, total_bytes) FROM system.tables WHERE "
                          + where.replace("table =", "name ="))
        if not meta or not meta[0][0] or not meta[0][1]:
            return None
        share = min(1.0, rows / float(meta[0][0]))     # several reads of one table can add up to more than it holds
        times = max(1.0, rows / float(meta[0][0]))
        sizes = self._rows(f"SELECT name, data_uncompressed_bytes FROM system.columns WHERE {where}")
        whole, known = float(meta[0][1]), sum(float(s) for _, s in sizes)
        if named is not None and known > 0:
            used = sum(float(s) for c, s in sizes if str(c).lower() in named)
            whole *= used / known      # small ("compact") parts report no column sizes: then every column counts
        return int(whole * share * times)

    # -- execution -----------------------------------------------------------------
    def execute(self, sql: str, preview_rows: int, timeout_s: float | None = None,
                max_bytes_billed: int | None = None) -> ExecResult:
        query_id = f"gulliver-{secrets.token_hex(8)}"
        settings = {**self._settings(timeout_s), "query_id": query_id, "cancel_http_readonly_queries_on_client_close": 1,
                    "buffer_size": RESPONSE_BUFFER}
        if self.tags:      # visible in system.processes and system.query_log
            settings["log_comment"] = ":".join(filter(None, (
                "gulliver", self.tags.get("receipt") or self.tags.get("kind"), self.tags.get("agent"))))
        preview: list[dict[str, Any]] = []
        total = 0
        with self._lock:
            self._query_id = query_id
        start = time.perf_counter()
        try:
            stream = self.client.query_row_block_stream(sql, settings=settings)
            columns = list(stream.source.column_names)
            with stream:
                for block in stream:
                    for row in block[: max(0, preview_rows - len(preview))]:
                        preview.append({c: _jsonable(v) for c, v in zip(columns, row, strict=False)})
                    total += len(block)
        except Exception as exc:
            raise EngineError(_first_line(exc)) from exc
        finally:
            with self._lock:
                self._query_id = None
        elapsed = time.perf_counter() - start
        return ExecResult(columns=columns, preview=preview, rows=total, elapsed_s=elapsed,
                          bytes_processed=_bytes_read(stream.source, total), cost_usd=self.cost_for(None, elapsed),
                          truncated=total > len(preview))

    def interrupt(self) -> str:
        """KILL QUERY from a second connection. SYNC waits until the server has stopped it."""
        with self._lock:
            query_id = self._query_id
        if query_id is None:
            return "nothing_running"
        killer = self._connect()
        try:
            killer.query(f"KILL QUERY WHERE query_id = {_text(query_id)} SYNC")
            left = killer.query(f"SELECT count() FROM system.processes WHERE query_id = {_text(query_id)}").result_rows
            return "unknown" if left[0][0] else "stopped"
        finally:
            killer.close()

    def cost_for(self, bytes_processed: int | None, runtime_s: float | None) -> float | None:
        if self.usd_per_hour is None:
            return 0.0
        return None if runtime_s is None else runtime_s / 3600.0 * self.usd_per_hour

    def data_version(self, tables: list[str]) -> str | None:
        """The set of active parts of each MergeTree table: every insert, delete, mutation or merge changes it."""
        if not tables:
            return None
        versions = []
        for ref in tables:
            names = self._split(ref)
            if names is None or not self._is_merge_tree(ref):
                return None
            rows = self._rows("SELECT count(), groupBitXor(cityHash64(name, modification_time)) FROM system.parts "
                              f"WHERE active AND database = {_text(names[0])} AND table = {_text(names[1])}")
            versions.append(f"{ref}:{rows[0][0]}:{rows[0][1]}")
        return "clickhouse:" + "|".join(versions)

    # -- portable SQL --------------------------------------------------------------
    text_type = "String"

    def text(self, expr: str) -> str:
        return f"ifNull(toString({expr}), '<gv-null>')"

    def md5_int(self, text_expr: str) -> str:
        return f"toInt64(bitShiftRight(reinterpretAsUInt32(reverse(substring(MD5({text_expr}), 1, 4))), 4))"

    def query_columns(self, sql: str) -> list[str]:
        return [str(r[0]) for r in self._rows(f"DESCRIBE TABLE ({sql})")]

    def query_column_types(self, sql: str) -> dict[str, str] | None:
        return {str(r[0]).lower(): str(r[1]) for r in self._rows(f"DESCRIBE TABLE ({sql})")}

    def sample_clause(self, fraction: float, seed: int, method: str) -> str:
        """For a table without row positions (a view, Distributed, Memory): every row on its own, not repeatable."""
        return f"WHERE rand({int(seed)}) % {BUCKETS} < {round(fraction * BUCKETS)}"

    def sample_clause_for(self, ref: str, fraction: float, seed: int, method: str) -> str:
        if not self._is_merge_tree(ref):
            return self.sample_clause(fraction, seed, method)
        position = "_part_offset" if method == "bernoulli" else f"intDiv(_part_offset, {GRANULE})"
        # PREWHERE: decided before the other columns are read, so a block sample really reads less
        return (f"PREWHERE cityHash64({int(seed)}, _part, {position}) % {BUCKETS} < {round(fraction * BUCKETS)}")


def _partition_column(key: str | None) -> str | None:
    """`toYYYYMM(ts)` -> `ts`: the column a filter must name to skip partitions."""
    if not key:
        return None
    try:
        columns = {c.name for c in sqlglot.parse_one(f"SELECT {key}", read="clickhouse").find_all(exp.Column)}
    except sqlglot.errors.SqlglotError:
        return key
    return columns.pop() if len(columns) == 1 else key


def _named_columns(sql: str) -> set[str] | None:
    """Lower-case names of all columns the query mentions; None when a * may stand for any of them."""
    try:
        tree = sqlglot.parse_one(sql, read="clickhouse")
    except sqlglot.errors.SqlglotError:
        return None
    for star in tree.find_all(exp.Star):
        if not isinstance(star.parent, exp.Count):
            return None
    return {c.name.lower() for c in tree.find_all(exp.Column)}


def _bytes_read(source: Any, rows: int) -> int | None:
    """The server's own count, sent before the first row. For a large result the query is still running then: only
    believe it when the server had read everything it planned to, or already knew about every row of the result."""
    summary = getattr(source, "summary", None) or {}

    def number(key: str) -> int:
        try:
            return int(summary.get(key) or 0)
        except (TypeError, ValueError):
            return 0

    planned = number("total_rows_to_read")
    if (planned and number("read_rows") >= planned) or (rows and number("result_rows") == rows):
        return number("read_bytes")
    return None


def _first_line(exc: Exception) -> str:
    lines = [ln.strip() for ln in str(exc).splitlines() if ln.strip()]
    text = next((ln for ln in lines if "DB::Exception" in ln or "Code:" in ln), lines[0] if lines else repr(exc))
    return text[:600]


def _jsonable(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return str(value)
