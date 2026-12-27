"""ClickHouse through its real HTTP driver.

  GULLIVER_TEST_CH_DSN=clickhouse://user@host:8123/db   a server you may write to (CI: a service container)
  otherwise                                             ClickHouse's own engine in this process (chdb), if installed
  otherwise                                             skipped
"""

from __future__ import annotations

import os
import threading
import time

import pytest

from gulliver import core, features
from gulliver.config import load_settings
from gulliver.engines import EngineError
from gulliver.engines.clickhouse import ClickHouseEngine

DSN = os.environ.get("GULLIVER_TEST_CH_DSN")
pytest.importorskip("clickhouse_connect", reason="pip install clickhouse-connect")
if not DSN:
    pytest.importorskip("chdb", reason="set GULLIVER_TEST_CH_DSN, or pip install chdb")
server_only = pytest.mark.skipif(not DSN, reason="needs a real server (GULLIVER_TEST_CH_DSN)")

ROWS = 1_200_000
SETUP = f"""
DROP VIEW IF EXISTS gv_recent; DROP TABLE IF EXISTS gv_events; DROP TABLE IF EXISTS gv_users;
DROP TABLE IF EXISTS gv_users_copy; DROP TABLE IF EXISTS gv_small;
CREATE TABLE gv_users (user_id UInt32, country String, age Nullable(UInt8)) ENGINE = MergeTree ORDER BY user_id;
INSERT INTO gv_users SELECT number, ['NL','BE','DE','FR'][1 + number % 4], if(number % 10 = 0, NULL, number % 80)
  FROM numbers(20000);
CREATE TABLE gv_events (event_id UInt64, user_id UInt32, amount Float64, note String, ts DateTime)
  ENGINE = MergeTree PARTITION BY toYYYYMM(ts) ORDER BY (user_id, event_id);
INSERT INTO gv_events SELECT number, cityHash64(number) % 20000, number % 100, repeat('x', 40),
  toDateTime('2025-01-01') + intDiv(number * 31536000, {ROWS}) FROM numbers({ROWS});
CREATE VIEW gv_recent AS SELECT * FROM gv_events WHERE ts >= '2025-07-01';
CREATE TABLE gv_users_copy ENGINE = MergeTree ORDER BY user_id AS
  SELECT user_id, if(user_id = 7, 'XX', country) AS country, age FROM gv_users WHERE user_id != 11;
CREATE TABLE gv_small (id UInt32, day Date) ENGINE = MergeTree ORDER BY id;
INSERT INTO gv_small SELECT number, toDate('2025-01-01') + number FROM numbers(100)
"""
ALL = "ts >= '2025-01-01'"     # the partition filter that the lint asks for


@pytest.fixture(scope="module")
def ch_dsn():
    stop = None
    dsn = DSN
    if not dsn:
        import chdb_server

        dsn, stop = chdb_server.start()
    engine = ClickHouseEngine(load_settings(dsn=dsn).connection(), read_only=False)
    for statement in SETUP.split(";"):
        engine.client.command(statement.strip())
    engine.close()
    yield dsn
    if stop:
        stop()


@pytest.fixture
def ch(ch_dsn, state):
    return load_settings(dsn=ch_dsn)


@pytest.fixture
def engine(ch):
    with ClickHouseEngine(ch.connection()) as eng:
        yield eng


def _truth(engine, sql):
    return engine.execute(f"SELECT count() AS n FROM ({sql})", preview_rows=1).preview[0]["n"]


def test_inspect_shows_size_partition_and_columns(ch):
    tables = {t["name"]: t for t in core.inspect(ch, limit=200)["tables"]}
    assert tables["gv_events"]["rows"] == ROWS and tables["gv_events"]["bytes"] > 40 * ROWS
    assert tables["gv_events"]["partitioned_by"] == "ts"
    assert tables["gv_recent"]["kind"] == "view"
    table = core.inspect(ch, table="gv_users")["table"]
    assert {c["name"]: c["type"] for c in table["columns"]}["age"] == "Nullable(UInt8)"
    assert core.inspect(ch, table="nope")["status"] == "error"


def test_estimate_knows_partitions_the_primary_key_and_columns(engine):
    full = engine.estimate("select * from gv_events").bytes
    month = engine.estimate("select * from gv_events where ts >= '2025-12-01'").bytes
    key = engine.estimate("select * from gv_events where user_id = 5").bytes
    assert full > 40 * ROWS
    assert month < full / 6
    assert key < full / 3
    assert engine.estimate("select * from gv_events").accuracy == "heuristic"
    with pytest.raises(EngineError, match="nope"):
        engine.estimate("select nope from gv_events")


def test_preflight_wants_the_partition_filter(ch):
    res = core.preflight(ch, "select count(*) from gv_events")
    assert res["status"] == "block" and any(f["rule"] == "GV004" for f in res["lint"])
    assert "autofix" not in res


@pytest.mark.parametrize("sql", [
    f"select event_id from gv_events where amount < 7 and {ALL}",
    f"select e.event_id, u.country from gv_events e join gv_users u on e.user_id = u.user_id where e.{ALL}",
    f"select user_id, sum(amount) from gv_events where {ALL} group by user_id",
    f"select distinct toDate(ts) as day, amount from gv_events where {ALL}",
    "select event_id from gv_recent where amount = 3",
])
@pytest.mark.parametrize("method", ["system", "bernoulli"])
def test_the_predicted_rows_hold_the_truth(ch, engine, sql, method):
    reh = core.rehearse(ch, sql, method=method)
    pred = reh["prediction"]["output_rows"]
    assert len(reh["rungs"]) == 3 and reh["method"] == method
    assert pred["low"] <= _truth(engine, sql) <= pred["high"], pred


def test_a_row_sample_repeats_for_a_seed_and_has_the_right_size(engine):
    def ids(seed, fraction=0.03):
        clause = engine.sample_clause_for("gv_events", fraction, seed, "bernoulli")
        return engine.execute(f"SELECT event_id FROM gv_events {clause} ORDER BY 1", preview_rows=10**6)

    first = ids(1)
    assert first.preview == ids(1).preview != ids(2).preview
    assert first.rows == pytest.approx(0.03 * ROWS, rel=0.05)


def test_a_block_sample_reads_only_its_blocks(engine):
    def read(method):
        clause = engine.sample_clause_for("gv_events", 0.05, 3, method)
        return engine.execute(f"SELECT max(note), sum(amount) FROM (SELECT * FROM gv_events {clause})", 1)

    block, row = read("system"), read("bernoulli")
    assert block.bytes_processed is not None and row.bytes_processed is not None
    assert block.bytes_processed < row.bytes_processed / 3


def test_run_returns_rows_and_a_receipt(ch):
    sql = f"select country, count() as n from gv_events e join gv_users u using (user_id) where {ALL} group by country"
    core.rehearse(ch, sql)
    run = core.run(ch, sql)
    assert run["status"] == "ok", run
    assert run["actual"]["rows"] == 4 and sum(r["n"] for r in run["preview"]) == ROWS
    assert run["actual"]["bytes"] > 0 and "rows" in run["predicted_vs_actual"]
    assert core.get_receipt(ch, run["receipt_id"])["status"] == "ok"


def test_the_loop_guard_sees_that_nothing_changed(ch, engine):
    first = engine.data_version(["gv_small"])
    assert first and first == engine.data_version(["gv_small"])
    assert engine.data_version(["gv_recent"]) is None     # a view: no reliable signal
    writer = ClickHouseEngine(ch.connection(), read_only=False)
    writer.client.command("INSERT INTO gv_small SELECT 1000, '2026-01-01'")
    writer.close()
    assert engine.data_version(["gv_small"]) != first


def test_check_finds_nulls_and_duplicates(ch):
    good = features.check(ch, "gv_users", unique=["user_id"], not_null=["country"])
    assert good["status"] == "ok", good
    bad = features.check(ch, "gv_users", not_null=["age"], unique=["country"])
    assert bad["status"] == "fail"


def test_diff_sees_changed_and_missing_rows(ch):
    # needs NULLs from the outer join: ClickHouse fills in 0 and '' unless Gulliver asks for them
    same = features.diff(ch, "gv_users", "gv_users", key=["user_id"])
    assert same["status"] == "ok" and same["identical"] is True, same
    res = features.diff(ch, "gv_users", "gv_users_copy", key=["user_id"])
    assert res["identical"] is False
    found = res["differences"]
    assert (found["only_in_left"]["count"], found["changed"]["count"]) == (1, 1), found
    assert found["only_in_left"]["sample"] == ["11"] and found["changed"]["columns"] == {"country": 1}


def test_your_own_outer_join_keeps_clickhouse_semantics(engine):
    sql = "select u.country as c from gv_small s left join gv_users u on u.user_id = s.id + 100000 limit 1"
    assert engine.execute(sql, 1).preview == [{"c": ""}]


def test_verify_answer_measures_a_fan_out(ch):
    from gulliver.answer_check import verify_answer

    sql = "select sum(a.user_id) as total from gv_users a join gv_users b on a.country = b.country"
    res = verify_answer(ch, sql)
    assert res["status"] == "fail" and any(f["rule"] == "GA001" for f in res["findings"]), res["not_checked"]


def test_profile_reads_a_table(ch):
    from gulliver.profile import profile

    res = profile(ch, "gv_users")
    assert res["status"] in ("ok", "warn"), res.get("error")
    age = next(c for c in res["columns"] if c["name"] == "age")
    assert age["nulls"] == 2000 and age["min"] == 1 and age["max"] == 79
    assert sum(b["count"] for b in age["histogram"]) == 18_000


@pytest.mark.parametrize(("sql", "code"), [
    ("select * from file('/etc/passwd', LineAsString)", "GS004"),
    ("select * from url('http://example.com/x', CSV, 'a String')", "GS004"),
    ("select * from remote('other', system, one)", "GS004"),
    ("select id from gv_small settings max_execution_time = 0", "GS002"),
])
def test_side_doors_never_reach_the_server(ch, sql, code):
    res = core.run(ch, sql)
    assert res["status"] == "block" and res["statement"]["code"] == code


def test_a_cloud_price_makes_time_cost_money(ch_dsn, state):
    paid = load_settings(dsn=ch_dsn + "?usd_per_hour=3600", budget_overrides={
        "day_usd": 100, "max_query_usd": 50, "approval_over_usd": 50, "velocity_usd": 0})
    sql = f"select user_id, count() from gv_events where {ALL} group by user_id"
    pre = core.preflight(paid, sql)
    assert pre["estimate"]["cost_usd"] is None
    reh = core.rehearse(paid, sql)
    assert reh["prediction"]["cost_usd"]["value"] > 0
    run = core.run(paid, sql)
    assert run["status"] == "ok" and run["actual"]["cost_usd"] == pytest.approx(run["actual"]["runtime_s"], rel=0.01)
    assert core.status(paid)["spent_today"]["usd"] > 0


@server_only
def test_the_server_refuses_writes_on_a_read_only_connection(engine):
    with pytest.raises(EngineError, match="(?i)readonly"):
        engine.execute("CREATE TABLE gv_no (a Int8) ENGINE = Memory", 0)


@server_only
def test_the_time_limit_stops_the_query_on_the_server(engine):
    start = time.monotonic()
    with pytest.raises(EngineError, match="(?i)timeout"):
        engine.execute("SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1", 1, timeout_s=1)
    assert time.monotonic() - start < 20


@server_only
def test_interrupt_really_stops_the_query_on_the_server(ch, engine):
    errors = []

    def work():
        try:
            engine.execute("SELECT count() FROM numbers(1000000000000) WHERE sipHash64(number) = 1", 1, timeout_s=120)
        except EngineError as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=work)
    thread.start()
    with ClickHouseEngine(ch.connection()) as other:
        running = "SELECT count() AS n FROM system.processes WHERE query_id = '{}'"
        for _ in range(100):
            query_id = engine._query_id
            if query_id and other.execute(running.format(query_id), 1).preview[0]["n"]:
                break
            time.sleep(0.05)
        engine.interrupt()
        assert other.execute(running.format(query_id), 1).preview[0]["n"] == 0
    thread.join(30)
    assert not thread.is_alive() and errors
