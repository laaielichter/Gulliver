from unittest.mock import MagicMock

import pytest

from gulliver.config import Connection, connection_from_dsn
from gulliver.engines import dialect_for
from gulliver.engines.base import EngineError, PlanNotSupported
from gulliver.engines.mysql import MySQLEngine


def adapter():
    client = MagicMock()
    cursor = client.cursor.return_value.__enter__.return_value
    return MySQLEngine(Connection("test", "mysql", {"database": "app"}), _client=client), client, cursor


def test_dsn():
    conn = connection_from_dsn("mariadb://user:p%40ss@host:3307/my%20db?ssl_ca=%2Fca.pem")
    assert conn.engine == "mysql"
    assert conn.params["database"] == "my db"
    assert conn.params["password"] == "p@ss"
    assert "password" not in conn.public_dict()
    assert dialect_for("mariadb") == "mysql"


def test_list_metadata():
    engine, client, cursor = adapter()
    cursor.fetchall.return_value = [("orders", "BASE TABLE", 100, 1000, 200), ("v", "VIEW", None, None, None)]
    tables = engine.list_tables(2)
    assert [(t.name, t.rows, t.bytes, t.kind) for t in tables] == [
        ("orders", 100, 1200, "table"), ("v", None, None, "view")]
    assert cursor.execute.call_args_list[0].args == ("START TRANSACTION READ ONLY",)
    assert cursor.execute.call_args_list[1].args[1] == ("app", 2)
    client.rollback.assert_called_once()


def test_table_and_columns():
    engine, client, cursor = adapter()
    cursor.fetchall.side_effect = [[("odd'name", "BASE TABLE", 2, 10, 1)], [("id", "bigint")]]
    info = engine.table_info("`odd'name`")
    assert info.columns == [{"name": "id", "type": "bigint"}]
    calls = cursor.execute.call_args_list
    assert calls[1].args[1] == calls[3].args[1] == ("app", "odd'name")
    assert "odd'name" not in calls[1].args[0]
    assert client.rollback.call_count == 2


def test_fail_closed_if_start_fails():
    engine, client, cursor = adapter()
    cursor.execute.side_effect = RuntimeError("cannot begin")
    with pytest.raises(EngineError):
        engine.list_tables()
    cursor.execute.assert_called_once_with("START TRANSACTION READ ONLY")
    client.rollback.assert_called_once()


def test_no_user_sql_or_sampling():
    engine, client, cursor = adapter()
    for sql in ["SELECT 1", "DROP TABLE orders", "INSERT INTO orders VALUES (1)"]:
        with pytest.raises(EngineError):
            engine.execute(sql, 1)
        with pytest.raises(EngineError):
            engine.estimate(sql)
        with pytest.raises(PlanNotSupported):
            engine.plan(sql, analyze=True)
    with pytest.raises(EngineError):
        engine.sample_clause(.1, 1, "system")
    assert engine.supported_methods() == ()
    client.cursor.assert_not_called()


def test_invalid_scope_and_missing():
    engine, client, cursor = adapter()
    for ref in ["other.orders", "orders; DROP TABLE orders", "a.b.c"]:
        assert engine.table_info(ref) is None
    client.cursor.assert_not_called()
    cursor.fetchall.return_value = []
    assert engine.table_info("missing") is None


def test_writable_disallowed():
    client = MagicMock()
    with pytest.raises(EngineError):
        MySQLEngine(Connection("test", "mysql", {"database": "app"}), read_only=False, _client=client)
    client.cursor.assert_not_called()


def test_rollback_failure_closes():
    engine, client, cursor = adapter()
    cursor.fetchall.return_value = []
    client.rollback.side_effect = RuntimeError("cannot rollback")
    with pytest.raises(EngineError, match="read-only metadata transaction"):
        engine.list_tables()
    client.close.assert_called_once()


def test_driver_options(monkeypatch):
    import sys
    driver = MagicMock()
    monkeypatch.setitem(sys.modules, "pymysql", driver)
    monkeypatch.setenv("MYSQL_PASSWORD", "secret")
    engine = MySQLEngine(Connection("test", "mysql", {"database": "app", "host": "db.example"}))
    options = driver.connect.call_args.kwargs
    assert options["autocommit"] is False
    assert options["local_infile"] is False
    assert options["ssl_verify_cert"] and options["ssl_verify_identity"]
    assert options["password"] == "secret"
    engine.close()
