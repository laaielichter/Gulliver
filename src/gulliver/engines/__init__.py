"""Engine registry. Drivers are imported lazily so only the engines you use need to be installed."""

from __future__ import annotations

from ..config import Connection
from .base import Engine, EngineError, Estimate, ExecResult, MissingDriver, TableInfo

ENGINES = ("duckdb", "postgres", "bigquery", "snowflake", "clickhouse", "sqlite", "mysql")
DIALECTS = {"duckdb": "duckdb", "postgres": "postgres", "bigquery": "bigquery", "snowflake": "snowflake",
            "clickhouse": "clickhouse", "sqlite": "sqlite", "mysql": "mysql"}


def get_engine(connection: Connection, read_only: bool = True) -> Engine:
    name = connection.engine.lower()
    if name == "duckdb":
        from .duckdb_engine import DuckDBEngine

        return DuckDBEngine(connection, read_only=read_only)
    if name in ("postgres", "postgresql"):
        from .postgres import PostgresEngine

        return PostgresEngine(connection, read_only=read_only)
    if name == "bigquery":
        from .bigquery import BigQueryEngine

        return BigQueryEngine(connection, read_only=read_only)
    if name == "snowflake":
        from .snowflake import SnowflakeEngine

        return SnowflakeEngine(connection, read_only=read_only)
    if name == "clickhouse":
        from .clickhouse import ClickHouseEngine

        return ClickHouseEngine(connection, read_only=read_only)
    if name == "sqlite":
        from .sqlite_engine import SQLiteEngine

        return SQLiteEngine(connection, read_only=read_only)
    if name in ("mysql", "mariadb"):
        from .mysql import MySQLEngine

        return MySQLEngine(connection, read_only=read_only)
    raise EngineError(f"Unknown engine '{connection.engine}'. Supported: {', '.join(ENGINES)}")


def dialect_for(engine_name: str) -> str:
    name = engine_name.lower()
    if name == "mariadb":
        return "mysql"
    return DIALECTS.get(name.replace("postgresql", "postgres"), name)


__all__ = ["Engine", "EngineError", "Estimate", "ExecResult", "MissingDriver", "TableInfo",
           "get_engine", "dialect_for", "ENGINES"]
