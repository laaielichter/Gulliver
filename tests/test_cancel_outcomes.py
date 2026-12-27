"""Cancelling says what became of the query in the database, and never claims more than was checked."""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import TimeoutError as FutureTimeout
from types import SimpleNamespace

import pytest

from gulliver import cancel, core
from gulliver.config import Connection, load_settings
from gulliver.engines import EngineError
from gulliver.engines.base import Engine
from gulliver.engines.bigquery import BigQueryEngine
from gulliver.engines.snowflake import SnowflakeEngine

LONG = "select count(*) from range(200000000000) t(i) where i % 7 = 3"


def _engine(outcome):
    def interrupt():
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return SimpleNamespace(interrupt=interrupt)


@pytest.mark.parametrize(("engines", "expected"), [
    ([], "nothing_running"),
    (["stopped"], "stopped"),
    (["stopped", "requested"], "requested"),
    (["stopped", RuntimeError("no network")], "unknown"),
    ([None], "unknown"),
    (["unknown", "unsupported"], "unsupported"),
])
def test_the_least_certain_engine_decides(engines, expected):
    token = cancel.CancelToken()
    for outcome in engines:
        token.attach(_engine(outcome))
    token.cancel()
    assert token.wait(1) == expected
    assert set(cancel.MEANING) == {"stopped", "requested", "unknown", "unsupported", "nothing_running"}


def test_an_answer_that_does_not_come_in_time_is_unknown():
    token = cancel.CancelToken()
    release = threading.Event()
    token.attach(SimpleNamespace(interrupt=lambda: release.wait(10) and "stopped"))
    token.cancel_in_background()
    assert token.cancelled and token.wait(0.05) == "unknown"
    release.set()
    assert token.wait(5) == "stopped"


def test_an_engine_without_interrupt_says_so():
    assert Engine.interrupt(SimpleNamespace()) == "unsupported"


def _cancelled(settings, work):
    token, out = cancel.CancelToken(), []

    def agent():
        marker = cancel.use(token)
        try:
            out.append(work())
        finally:
            cancel.reset(marker)

    thread = threading.Thread(target=agent)
    thread.start()
    time.sleep(1.0)
    token.cancel_in_background()
    thread.join(30)
    assert not thread.is_alive()
    return out[0]


def test_a_cancelled_run_says_so_in_the_receipt(settings):
    run = _cancelled(settings, lambda: core.run(settings, LONG))
    assert (run["status"], run["reason"], run["database_query"]) == ("error", "cancelled", "stopped")
    assert core.get_receipt(settings, run["receipt_id"], fmt="json")["receipt"]["database_query"] == "stopped"


def test_a_cancelled_rehearsal_stops_the_ladder(settings, monkeypatch):
    from gulliver.engines.duckdb_engine import DuckDBEngine

    real, rungs = DuckDBEngine.execute, []

    def slow(self, sql, *args, **kwargs):
        if "SAMPLE" in sql:
            rungs.append(sql)
            sql = LONG
        return real(self, sql, *args, **kwargs)

    monkeypatch.setattr(DuckDBEngine, "execute", slow)
    reh = _cancelled(settings, lambda: core.rehearse(settings, "select user_id from events where amount > 5"))
    assert (reh["status"], reh["reason"], reh["database_query"]) == ("error", "cancelled", "stopped")
    assert len(rungs) == 1


class Job:
    def __init__(self, polls=2, times_out=False):
        self.state, self.polls, self.times_out, self.cancelled = "RUNNING", polls, times_out, False

    def cancel(self):
        self.cancelled = True

    def reload(self):
        self.polls -= 1
        if self.cancelled and self.polls <= 0:
            self.state = "DONE"

    def result(self, timeout=None, page_size=None):
        if self.times_out:
            raise FutureTimeout()
        while self.state != "DONE":
            time.sleep(0.01)
        raise RuntimeError("Job execution was cancelled: User requested cancellation")


def _bigquery(job, seen=None):
    def query(sql, job_config=None):
        if seen is not None:
            seen.append(job_config)
        return job

    return BigQueryEngine(Connection("bq", "bigquery", {}), _client=SimpleNamespace(query=query))


def test_bigquery_waits_until_the_job_is_done():
    job = Job()
    engine = _bigquery(job)
    errors = []

    def work():
        try:
            engine.execute("select 1", 1)
        except EngineError as exc:
            errors.append(str(exc))

    thread = threading.Thread(target=work)
    thread.start()
    while engine._job is None:
        time.sleep(0.01)
    assert engine.interrupt() == "stopped" and job.state == "DONE"
    thread.join(5)
    assert errors and engine.interrupt() == "nothing_running"


def test_a_bigquery_job_is_cancelled_when_the_time_limit_passes():
    job, seen = Job(times_out=True), []
    with pytest.raises(EngineError, match="time limit.*stopped"):
        _bigquery(job, seen).execute("select 1", 1, timeout_s=2)
    assert job.cancelled and seen[0]["job_timeout_ms"] == 2000     # and the server has the limit as well


def test_snowflake_cancels_its_own_session_and_promises_no_more():
    calls = []

    class Cursor:
        description = None

        def execute(self, sql, params=None):
            calls.append((sql, params))

        def close(self):
            pass

    engine = SnowflakeEngine(Connection("sf", "snowflake", {}),
                             _conn=SimpleNamespace(cursor=Cursor, session_id="42"))
    assert engine.interrupt() == "nothing_running" and calls == []
    engine._busy = True
    assert engine.interrupt() == "requested"
    assert calls == [("SELECT SYSTEM$CANCEL_ALL_QUERIES(%s)", [42])]


def test_a_stopped_paid_query_is_booked_with_what_is_known(state):
    from gulliver.reservations import reserve

    settings = load_settings(dsn=":memory:", budget_overrides={"day_usd": 3.0, "velocity_usd": 0})
    token = cancel.CancelToken()
    token.attach(_engine("unknown"))
    marker = cancel.use(token)
    try:
        with pytest.raises(EngineError), reserve(settings, SimpleNamespace(name="fake", billed=True), cost=1.0,
                                                 kind="run", connection="c", sql_hash="h", timeout_s=60):
            token.cancel()
            raise EngineError("interrupted")
    finally:
        cancel.reset(marker)
    line = json.loads((settings.state_dir / "ledger.jsonl").read_text().splitlines()[-1])
    assert (line["kind"], line["cost_usd"], line["database_query"]) == ("interrupted", 1.0, "unknown")


def test_ctrl_c_reaches_the_database(settings, monkeypatch):
    stopped = []
    monkeypatch.setattr("gulliver.engines.duckdb_engine.DuckDBEngine.interrupt", lambda self: stopped.append(1))
    with pytest.raises(KeyboardInterrupt), core._engine(settings, None):
        raise KeyboardInterrupt
    assert stopped == [1]
