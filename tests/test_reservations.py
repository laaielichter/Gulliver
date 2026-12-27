"""Agents that work at the same time share one budget: together they never get past it."""

from __future__ import annotations

import json
import multiprocessing
import os
import subprocess
import sys
import threading
from datetime import timedelta
from types import SimpleNamespace

import pytest

from gulliver import cancel, core, identity, reservations
from gulliver.audit import _locked
from gulliver.config import ConfigError, load_settings
from gulliver.engines import EngineError
from gulliver.engines.base import EXACT, Estimate
from gulliver.engines.duckdb_engine import DuckDBEngine
from gulliver.reservations import OverBudget, reserve
from gulliver.store import Store, iso, now_utc

BILLED = SimpleNamespace(name="fake", billed=True)
FREE = SimpleNamespace(name="duckdb", billed=False)


def _settings(state, **budget):
    limits = {"max_query_usd": 5.0, "day_usd": 3.0, "velocity_usd": 0, **budget}
    return load_settings(dsn=":memory:", budget_overrides=limits)


def _hold(settings, cost=1.0, engine=BILLED, timeout_s=60.0):
    return reserve(settings, engine, cost=cost, kind="run", connection="c", sql_hash="h", timeout_s=timeout_s)


def _file(settings):
    path = settings.state_dir / "reservations.json"
    return json.loads(path.read_text()) if path.exists() else {}


def _ledger(settings):
    path = settings.state_dir / "ledger.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def _spend(home, cost, queue):
    """One agent in its own process: reserve, work, settle. Reports whether it was allowed."""
    os.environ["GULLIVER_HOME"] = home
    settings = _settings(None)
    try:
        with _hold(settings, cost) as hold:
            hold.settle({"kind": "run", "cost_usd": cost})
        queue.put("ok")
    except OverBudget as exc:
        queue.put(exc.reason)


def test_processes_together_never_pass_the_day_budget(state):
    ctx = multiprocessing.get_context("spawn")
    queue = ctx.Queue()
    workers = [ctx.Process(target=_spend, args=(str(state), 0.5, queue)) for _ in range(12)]
    for w in workers:
        w.start()
    answers = [queue.get(timeout=120) for _ in workers]
    for w in workers:
        w.join()
    settings = _settings(state)
    assert answers.count("ok") == 6
    assert Store(settings.state_dir).spent_today()["usd"] == pytest.approx(3.0)
    assert _file(settings) == {}


def test_threads_that_overlap_never_pass_the_day_budget(state):
    settings = _settings(state)
    inside, answers, lock = threading.Barrier(3, timeout=30), [], threading.Lock()

    def agent():
        try:
            with _hold(settings, 1.0) as hold:
                inside.wait()                 # all three winners are running at the same moment
                hold.settle({"kind": "run", "cost_usd": 1.0})
            answer = "ok"
        except OverBudget as exc:
            answer = exc.reason
        with lock:
            answers.append(answer)

    threads = [threading.Thread(target=agent) for _ in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert answers.count("ok") == 3
    assert Store(settings.state_dir).spent_today()["usd"] == pytest.approx(3.0)


def test_waiting_and_used_up_are_told_apart(state):
    settings = _settings(state)
    with _hold(settings, 2.5) as hold:
        with pytest.raises(OverBudget) as busy, _hold(settings, 1.0):
            pass
        assert busy.value.reason == "budget_reserved" and "Wait" in reservations.next_step(busy.value)
        hold.settle({"kind": "run", "cost_usd": 2.5})
    with pytest.raises(OverBudget) as gone, _hold(settings, 1.0):
        pass
    assert gone.value.reason == "day_budget" and "human" in reservations.next_step(gone.value)


def test_a_cheaper_result_gives_the_rest_back(state):
    settings = _settings(state)
    with _hold(settings, 3.0) as hold:
        hold.settle({"kind": "run", "cost_usd": 0.5})
    with _hold(settings, 2.5) as hold:
        assert hold.allowance_usd == pytest.approx(2.5)
        assert hold.cap(5.0) == pytest.approx(2.5)      # the engine's hard stop is what is left, not max_query_usd
        assert hold.cap(1.0) == pytest.approx(1.0)


def test_an_unknown_cost_is_held_at_the_query_limit(state):
    settings = _settings(state, max_query_usd=2.0)
    with _hold(settings, None) as hold:
        assert hold.usd == pytest.approx(2.0)
        with pytest.raises(OverBudget), _hold(settings, 1.5):
            pass


def test_agent_and_session_limits_count_their_own_holds(state):
    settings = _settings(state, day_usd=100.0, agent_day_usd={"a": 1.0}, session_usd=1.0)
    with identity.use(identity.Identity("a", session="s1")), _hold(settings, 0.8):
        with pytest.raises(OverBudget) as exc, _hold(settings, 0.8):
            pass
        assert exc.value.reason == "budget_reserved"
        with identity.use(identity.Identity("b", session="s2")), _hold(settings, 0.8):
            assert len(_file(settings)) == 2


def test_a_refused_query_costs_nothing_and_a_stopped_one_is_booked(state):
    settings = _settings(state)
    with pytest.raises(EngineError), _hold(settings, 1.0):
        raise EngineError("syntax")
    assert _ledger(settings) == [] and _file(settings) == {}

    token = cancel.CancelToken()
    marker = cancel.use(token)
    try:
        with pytest.raises(EngineError), _hold(settings, 1.0):
            token.cancel()
            raise EngineError("interrupted")
    finally:
        cancel.reset(marker)
    line = _ledger(settings)[-1]
    assert (line["kind"], line["assumed"], line["cost_usd"]) == ("interrupted", True, 1.0)
    assert _file(settings) == {}


@pytest.mark.skipif(os.name != "posix", reason="a dead process is only recognised by its deadline on Windows")
def test_the_hold_of_a_killed_process_is_booked_as_spent(state):
    settings = _settings(state)
    code = ("import os\nfrom gulliver.config import load_settings\nfrom gulliver.reservations import reserve\n"
            "from types import SimpleNamespace as N\n"
            "s = load_settings(dsn=':memory:', budget_overrides={'day_usd': 3.0})\n"
            "with reserve(s, N(name='fake', billed=True), cost=2.0, kind='run', connection='c', sql_hash='h',"
            " timeout_s=600):\n    os._exit(9)\n")
    env = {**os.environ, "GULLIVER_HOME": str(state), "GULLIVER_AGENT": "crashed"}
    assert subprocess.run([sys.executable, "-c", code], env=env, check=False).returncode == 9
    assert len(_file(settings)) == 1
    with pytest.raises(OverBudget) as exc, _hold(settings, 1.5):
        pass
    assert exc.value.reason == "day_budget"
    line = _ledger(settings)[-1]
    assert line["agent"] == "crashed" and line["cost_usd"] == 2.0 and line["assumed"] is True
    assert _file(settings) == {}


def test_a_hold_past_its_deadline_is_recovered(state):
    settings = _settings(state)
    Store(settings.state_dir)._ensure()
    old = {"x": {"usd": 1.0, "agent": "a", "pid": os.getpid(), "host": "elsewhere",
                 "expires_at": iso(now_utc() - timedelta(minutes=1))},
           "y": {"usd": 1.0, "agent": "a", "pid": 1, "host": "elsewhere",
                 "expires_at": iso(now_utc() + timedelta(minutes=5))}}
    (settings.state_dir / "reservations.json").write_text(json.dumps(old))
    with _hold(settings, 1.0) as hold:
        assert set(_file(settings)) == {"y", hold.id}
    assert [e["hold"] for e in _ledger(settings)] == ["x"]


def test_a_damaged_file_stops_the_run_instead_of_forgetting_the_holds(state):
    settings = _settings(state)
    Store(settings.state_dir)._ensure()
    (settings.state_dir / "reservations.json").write_text("{oops")
    with pytest.raises(ConfigError, match="damaged"), _hold(settings, 1.0):
        pass
    assert core.status(settings)["reserved_now"] == {"usd": None, "queries": None}


def test_free_engines_hold_nothing(state):
    settings = _settings(state, day_usd=0.0)
    with _hold(settings, 0.0, engine=FREE) as hold:
        hold.settle({"kind": "run", "cost_usd": 0.0})
    assert not (settings.state_dir / "reservations.json").exists() and len(_ledger(settings)) == 1


def test_the_lock_keeps_others_out(tmp_path):
    order, target = [], tmp_path / "f"

    def second():
        with _locked(target):
            order.append("second")

    with _locked(target):
        thread = threading.Thread(target=second)
        thread.start()
        thread.join(0.3)
        order.append("first")
    thread.join(10)
    assert order == ["first", "second"]


class Paid(DuckDBEngine):
    billed = True

    def estimate(self, sql):
        est = super().estimate(sql)
        return Estimate(bytes=est.bytes, rows=est.rows, cost_usd=1.0, accuracy=EXACT, source="fake")

    def execute(self, sql, preview_rows, timeout_s=None, max_bytes_billed=None):
        res = super().execute(sql, preview_rows, timeout_s, max_bytes_billed)
        res.cost_usd = 1.0
        return res


def test_run_rehearse_and_checks_all_respect_the_holds(demo_db, state, monkeypatch):
    from gulliver import features

    monkeypatch.setattr(core, "get_engine", lambda conn, read_only=True: Paid(conn, read_only))
    s = load_settings(dsn=demo_db, budget_overrides={"max_query_usd": 5, "approval_over_usd": 5, "day_usd": 3.0,
                                                     "rehearse_over_usd": 50, "velocity_usd": 0})
    sql = "select count(*) from events where user_id = 3"
    with _hold(s, 2.5):
        ran = core.run(s, sql)
        assert ran["status"] == "block" and ran["reason"] == "budget_reserved"
        reh = core.rehearse(s, sql)
        assert reh["status"] == "error" and "held by queries that are running now" in reh["error"]
        chk = features.check(s, "events", unique=["event_id"])
        assert chk["status"] == "block" and "held by queries" in chk["next_step"]
        assert core.status(s)["reserved_now"] == {"usd": 2.5, "queries": 1}
        assert core.status(s)["remaining_today_usd"] == pytest.approx(0.5)
    assert core.run(s, sql)["status"] == "ok"
    assert _file(s) == {} and core.status(s)["spent_today"]["usd"] == pytest.approx(1.0)


def test_velocity_counts_what_is_running(demo_db, state, monkeypatch):
    monkeypatch.setattr(core, "get_engine", lambda conn, read_only=True: Paid(conn, read_only))
    s = load_settings(dsn=demo_db, budget_overrides={"max_query_usd": 5, "approval_over_usd": 5, "day_usd": 30.0,
                                                     "rehearse_over_usd": 50, "velocity_usd": 2.0})
    with _hold(s, 1.5):
        res = core.run(s, "select count(*) from events where user_id = 3")
    assert res["status"] == "needs_approval" and res["reason"] == "velocity"
