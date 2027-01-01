"""MySQL/MariaDB metadata-only adapter. No user SQL reaches the driver."""
from __future__ import annotations

import os
from typing import Any

from ..config import Connection
from ..identifiers import parse_table_ref
from .base import Engine, EngineError, Estimate, ExecResult, MissingDriver, PlanNotSupported, TableInfo

_TABLES = ("SELECT TABLE_NAME, TABLE_TYPE, TABLE_ROWS, DATA_LENGTH, INDEX_LENGTH "
           "FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s")
_COLUMNS = ("SELECT COLUMN_NAME, COLUMN_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA = %s AND TABLE_NAME = %s ORDER BY ORDINAL_POSITION")
_DISABLED = "MySQL/MariaDB supports metadata only; query execution, estimates and sampling are not available yet."


class MySQLEngine(Engine):
    name = "mysql"
    dialect = "mysql"

    def __init__(self, connection: Connection, read_only: bool = True, _client: Any = None):
        if not read_only:
            raise EngineError("MySQL/MariaDB is metadata-only and cannot open a writable connection.")
        super().__init__(connection, read_only=True)
        self.database = str(self.params.get("database") or "")
        if not self.database:
            raise EngineError("Specify a MySQL/MariaDB database in the connection.")
        self.client = _client if _client is not None else self._connect()

    def _connect(self) -> Any:
        try:
            import pymysql
        except ImportError as exc:
            raise MissingDriver("MySQL/MariaDB needs PyMySQL: pip install 'gulliver-mcp[mysql]'") from exc
        try:
            return pymysql.connect(
                host=str(self.params.get("host") or "localhost"),
                port=int(self.params.get("port") or 3306),
                user=str(self.params.get("user") or ""),
                password=str(self.params.get("password") or os.environ.get("MYSQL_PASSWORD") or ""),
                database=self.database, autocommit=False, local_infile=False,
                connect_timeout=10, read_timeout=30, write_timeout=30,
                ssl_ca=self.params.get("ssl_ca"),
                ssl_verify_cert=True, ssl_verify_identity=True,
            )
        except Exception as exc:
            raise EngineError("Could not connect to MySQL/MariaDB. Check connection settings and TLS.") from exc

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass

    def _rows(self, sql: str, params: tuple) -> list[tuple]:
        # Every operation starts a read-only transaction. Never run metadata
        # queries if START fails, and never reuse a session after rollback fails.
        try:
            with self.client.cursor() as cursor:
                cursor.execute("START TRANSACTION READ ONLY")
                cursor.execute(sql, params)
                return [tuple(row) for row in cursor.fetchall()]
        except Exception as exc:
            raise EngineError("MySQL/MariaDB metadata read failed.") from exc
        finally:
            try:
                self.client.rollback()
            except Exception as exc:
                self.close()
                raise EngineError("Could not end the read-only metadata transaction.") from exc

    def _info(self, row: tuple, ref: str | None = None) -> TableInfo:
        name, kind, rows, data, indexes = row
        size = int(data) + int(indexes) if data is not None and indexes is not None else None
        return TableInfo(name=ref or name, rows=int(rows) if rows is not None else None, bytes=size,
                         kind="view" if kind == "VIEW" else "table",
                         notes=["information_schema row and storage counts may be estimates; not query scan bytes"])

    def list_tables(self, limit: int = 50) -> list[TableInfo]:
        if not 1 <= limit <= 500:
            raise EngineError("Metadata table limit must be between 1 and 500.")
        return [self._info(row) for row in self._rows(
            _TABLES + " ORDER BY COALESCE(DATA_LENGTH, 0) + COALESCE(INDEX_LENGTH, 0) DESC, TABLE_NAME LIMIT %s",
            (self.database, int(limit)))]

    def table_info(self, ref: str) -> TableInfo | None:
        parsed = parse_table_ref(ref, self.dialect)
        if parsed is None or parsed.is_function:
            return None
        catalog, schema, name = parsed.parts()
        if catalog or (schema is not None and schema != self.database):
            return None
        rows = self._rows(_TABLES + " AND TABLE_NAME = %s", (self.database, name))
        if not rows:
            return None
        info = self._info(rows[0], ref)
        info.columns = [{"name": n, "type": t} for n, t in self._rows(_COLUMNS, (self.database, name))]
        return info

    def estimate(self, sql: str) -> Estimate:
        raise EngineError(_DISABLED)

    def plan(self, sql: str, analyze: bool = False, timeout_s: float | None = None) -> Any:
        raise PlanNotSupported(_DISABLED)

    def execute(self, sql: str, preview_rows: int, timeout_s: float | None = None,
                max_bytes_billed: int | None = None) -> ExecResult:
        raise EngineError(_DISABLED)

    def sample_clause(self, fraction: float, seed: int, method: str) -> str:
        raise EngineError(_DISABLED)

    def supported_methods(self) -> tuple[str, ...]:
        return ()
