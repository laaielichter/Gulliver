"""Warehouse adapters tested with fakes (no cloud account needed)."""

from types import SimpleNamespace

import pytest

from gulliver.config import Connection
from gulliver.engines import get_engine
from gulliver.engines.base import EngineError, MissingDriver
from gulliver.engines.bigquery import TIB, BigQueryEngine
from gulliver.engines.postgres import estimate_from_plan
from gulliver.engines.snowflake import SnowflakeEngine, estimate_from_explain


def test_postgres_plan_estimate():
    plan = [{"Plan": {"Node Type": "Hash Join", "Plan Rows": 1200, "Total Cost": 4521.3, "Plans": [
        {"Node Type": "Seq Scan", "Relation Name": "events", "Schema": "public", "Plan Rows": 100000},
        {"Node Type": "Index Scan", "Relation Name": "users", "Plan Rows": 50, "Plan Width": 40},
    ]}}]
    est = estimate_from_plan(plan, lambda schema, rel: 8_000_000 if rel == "events" else None)
    assert est.rows == 1200
    assert est.bytes == 8_000_000 + 50 * 40
    assert est.accuracy == "heuristic"


def test_snowflake_explain_estimate():
    est = estimate_from_explain({"GlobalStats": {"partitionsTotal": 100, "partitionsAssigned": 5,
                                                 "bytesAssigned": 123456}})
    assert est.bytes == 123456 and est.accuracy == "upper_bound" and est.cost_usd is None
    assert any("95%" in n for n in est.notes)


def test_snowflake_cost_model():
    eng = SnowflakeEngine(Connection("sf", "snowflake", {"credits_per_hour": 2, "credit_usd": 3}), _conn=object())
    assert eng.cost_for(None, 3600) == pytest.approx(6.0)
    assert eng.cost_for(None, None) is None
    assert eng.sample_clause(0.01, 7, "system") == "SAMPLE SYSTEM (1) SEED (7)"


class FakeJob:
    def __init__(self, processed, tables=1, rows=None):
        self.total_bytes_processed = processed
        self.total_bytes_billed = processed
        self.referenced_tables = [object()] * tables
        self._rows = rows or []

    def result(self, timeout=None, page_size=None):
        return FakeResult(self._rows)


class FakeResult(list):
    schema = [SimpleNamespace(name="n")]


class FakeClient:
    def __init__(self):
        self.calls = []

    def query(self, sql, job_config=None):
        self.calls.append((sql, job_config))
        if job_config.get("dry_run"):
            return FakeJob(2 * TIB)
        return FakeJob(TIB // 2, rows=[(1,), (2,), (3,)])


def test_bigquery_dry_run_cost_and_cap():
    client = FakeClient()
    client.get_table = lambda ref: SimpleNamespace(clustering_fields=None, table_type="TABLE")
    eng = BigQueryEngine(Connection("bq", "bigquery", {"project": "p"}), _client=client)
    est = eng.estimate("select 1")
    assert est.accuracy == "exact"
    assert est.cost_usd == pytest.approx(12.5)
    assert eng.max_bytes_for_cost(6.25) == TIB
    res = eng.execute("select n from t", preview_rows=2, max_bytes_billed=123)
    assert res.rows == 3 and len(res.preview) == 2 and res.truncated
    assert client.calls[-1][1]["maximum_bytes_billed"] >= 10 * 1024**2
    assert eng.sample_clause(0.03, 1, "system") == "TABLESAMPLE SYSTEM (3 PERCENT)"


class AccuracyClient:
    """A dry run whose answer carries BigQuery's own accuracy (or not), over tables that may be clustered."""

    def __init__(self, said=None, tables=None):
        self.said = said
        self.tables = tables or {}

    def query(self, sql, job_config=None):
        job = FakeJob(TIB)
        job.referenced_tables = list(self.tables) or ["t"]
        job._properties = {"statistics": {"query": {"totalBytesProcessedAccuracy": self.said} if self.said else {}}}
        return job

    def get_table(self, ref):
        if self.tables.get(ref) is None:
            raise RuntimeError("no access")
        return self.tables[ref]


def _bq(client):
    return BigQueryEngine(Connection("bq", "bigquery", {"project": "p"}), _client=client).estimate("select 1")


@pytest.mark.parametrize(("said", "label"), [("PRECISE", "exact"), ("UPPER_BOUND", "upper_bound"),
                                             ("LOWER_BOUND", "lower_bound"), ("UNKNOWN", "unknown")])
def test_bigquery_accuracy_is_what_bigquery_says(said, label):
    est = _bq(AccuracyClient(said))
    assert est.accuracy == label
    assert est.cost_usd == pytest.approx(6.25)       # the budget gate keeps using the reported bytes
    assert (label == "exact") == (len(est.notes) == 1)


def test_bigquery_accuracy_from_the_tables_when_the_answer_has_none():
    plain = SimpleNamespace(clustering_fields=None, table_type="TABLE")
    clustered = SimpleNamespace(clustering_fields=["user_id"], table_type="TABLE")
    view = SimpleNamespace(clustering_fields=None, table_type="EXTERNAL")
    assert _bq(AccuracyClient(tables={"a": plain})).accuracy == "exact"
    assert _bq(AccuracyClient(tables={"a": plain, "b": clustered})).accuracy == "upper_bound"
    assert _bq(AccuracyClient(tables={"a": plain, "b": view})).accuracy == "unknown"
    assert _bq(AccuracyClient(tables={"a": None})).accuracy == "unknown"


def test_bigquery_accuracy_field_is_where_the_real_driver_puts_it():
    bigquery = pytest.importorskip("google.cloud.bigquery")
    job = bigquery.QueryJob.from_api_repr(
        {"jobReference": {"projectId": "p", "jobId": "j"}, "configuration": {"query": {"query": "select 1"}},
         "statistics": {"totalBytesProcessed": "10", "query": {"totalBytesProcessed": "10",
                                                               "totalBytesProcessedAccuracy": "UPPER_BOUND"}}},
        client=SimpleNamespace(project="p"))
    eng = BigQueryEngine(Connection("bq", "bigquery", {}), _client=object())
    assert eng._dry_run_accuracy(job)[0] == "upper_bound"


def test_missing_drivers_have_install_hint():
    for engine, extra in (("postgres", "postgres"), ("bigquery", "bigquery"), ("snowflake", "snowflake")):
        params = {"dsn": "postgresql://x@localhost/db"} if engine == "postgres" else {}
        try:
            get_engine(Connection("x", engine, params)).close()
        except MissingDriver as exc:
            assert f"gulliver-mcp[{extra}]" in str(exc)
        except EngineError:
            pass  # driver installed but nothing to connect to: also fine here


def test_unknown_engine():
    with pytest.raises(EngineError):
        get_engine(Connection("x", "oracle"))


def test_clickhouse_dsn_and_the_password_stays_hidden():
    from gulliver.config import connection_from_dsn

    conn = connection_from_dsn("clickhouse://me:p%40ss@ch.example:8443/app?secure=true&usd_per_hour=2")
    assert conn.engine == "clickhouse"
    assert conn.params == {"host": "ch.example", "port": 8443, "user": "me", "password": "p@ss", "database": "app",
                           "secure": "true", "usd_per_hour": "2"}
    assert "p@ss" not in str(conn.public_dict())


def test_clickhouse_money_is_time():
    from gulliver.engines.clickhouse import ClickHouseEngine

    free = ClickHouseEngine(Connection("ch", "clickhouse", {}), _client=object())
    assert free.billed is False and free.cost_for(10**12, 100.0) == 0.0
    paid = ClickHouseEngine(Connection("ch", "clickhouse", {"usd_per_hour": 1.8}), _client=object())
    assert paid.billed is True and paid.cost_for(None, 1800) == pytest.approx(0.9) and paid.cost_for(1, None) is None


def test_clickhouse_gets_no_unproven_rewrite():
    from gulliver import fixer

    sql = "select id from events where date(ts) = '2025-01-01'"
    assert fixer.rewrite(sql, "duckdb", mode="all")["changes"]
    out = fixer.rewrite(sql, "clickhouse", mode="all")
    assert out["changes"] == [] and out["fixed_sql"] == sql and "ClickHouse" in out["note"]
