"""Adaptive rehearsals: each result decides the next sample, and every stop has a reason."""

from __future__ import annotations

import duckdb
import pytest

from gulliver import adaptive, core
from gulliver.adaptive import next_fraction, rows_needed, width
from gulliver.config import load_settings
from gulliver.extrapolate import WIDTH_HIGH, Fit, fit_output_rows, fit_power_law, poisson_range


def _next(done, seen, kind="linear", runtime=0.5, limit_s=900.0, **more):
    rows = fit_output_rows(done, seen, kind, joins=more.pop("joins", False))
    time = fit_power_law("runtime_s", done, [runtime * f for f in done])
    return next_fraction(done, seen, rows, time, limit_s, **more)


def test_enough_matches_at_one_percent_is_enough():
    choice = _next([0.01], [5000])
    assert (choice.fraction, choice.code) == (None, "reliable")


def test_few_matches_jump_straight_to_a_large_enough_step():
    assert _next([0.01], [5]).fraction == 0.1         # 3% would hold about 15: not enough, so it is skipped
    assert _next([0.01], [12]).fraction == 0.03


def test_nothing_found_is_tried_once_more_and_then_left():
    assert _next([0.01], [0]).fraction == 0.1
    assert _next([0.01, 0.1], [0, 0], small_rows=10).code == "no_gain"
    assert _next([0.01, 0.1], [0, 0]).code == "small"      # at most 37 rows: no decision depends on it


def test_whole_groups_are_not_sampled_again_and_again():
    choice = _next([0.01], [0], kind="threshold")
    assert (choice.fraction, choice.code) == (None, "cannot_tell")


def test_groups_go_on_until_they_level_off():
    assert _next([0.01, 0.03], [4000, 9000], kind="keys").fraction == 0.1
    done, seen = [0.01, 0.03, 0.1], [1588, 3108, 3969]
    assert _next(done, seen, kind="keys").code == "reliable"


def test_unknown_growth_stops_at_ten_percent():
    assert _next([0.01, 0.03], [4000, 4200], kind="unknown").fraction == 0.1
    assert _next([0.01, 0.03, 0.1], [4000, 4200, 4900], kind="unknown").code == "no_gain"


def test_it_never_goes_past_the_largest_step():
    choice = _next([0.01, 0.03, 0.1], [540, 1650, 4780], kind="keys", max_fraction=0.1)
    assert (choice.fraction, choice.code) == (None, "max_fraction")


def test_a_runtime_near_the_limit_keeps_it_going():
    assert _next([0.01], [5000], runtime=800).fraction == 0.03      # 200-3200 s against a limit of 900
    assert _next([0.01], [5000], runtime=80_000).code == "reliable"  # hopeless: no need to measure that better


def test_rows_needed_is_the_smallest_count_that_reaches_the_width():
    n = rows_needed(WIDTH_HIGH)
    low, high = poisson_range(n)
    before = poisson_range(n - 1)
    assert high / low <= WIDTH_HIGH < before[1] / before[0]


def test_width_of_open_and_exact_ranges():
    def fit(low, high):
        return Fit("m", 1.0, low, high, 1.0, "low", 1)

    assert width(fit(5, 5)) == 1.0 and width(fit(0, 0)) == 1.0
    assert width(fit(0, 5)) == width(fit(None, 5)) == width(fit(1, None)) == float("inf")


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("adaptive") / "a.duckdb")
    con = duckdb.connect(path)
    con.execute("create table t as select i as id, hash(i) % 5000 as k, hash(i * 3) % 1000 as r from range(300000) x(i)")
    con.close()
    return path


def test_an_easy_query_reads_one_percent_and_a_hard_one_more(db, state):
    s = load_settings(dsn=db)
    easy = core.rehearse(s, "select id from t where r < 500", adapt=True)
    assert [r["fraction"] for r in easy["rungs"]] == [0.01]
    assert easy["adaptive"]["stopped"] == "reliable" and easy["adaptive"]["read_fraction"] == 0.01
    hard = core.rehearse(s, "select k, count(*) from t group by k", adapt=True)
    assert len(hard["rungs"]) >= 3
    pred = hard["prediction"]["output_rows"]
    assert pred["low"] <= 5000 <= pred["high"]


def test_the_default_is_still_the_fixed_ladder(db, state):
    reh = core.rehearse(load_settings(dsn=db), "select id from t where r < 500")
    assert [r["fraction"] for r in reh["rungs"]] == [0.01, 0.03, 0.1] and "adaptive" not in reh


def test_the_budget_still_stops_it(db, state, monkeypatch):
    from test_reservations import Paid

    monkeypatch.setattr(core, "get_engine", lambda conn, read_only=True: Paid(conn, read_only))
    s = load_settings(dsn=db, budget_overrides={"max_query_usd": 5, "approval_over_usd": 5, "day_usd": 2.0,
                                                "rehearse_over_usd": 50, "velocity_usd": 0})
    reh = core.rehearse(s, "select k, count(*) from t group by k", adapt=True)
    assert len(reh["rungs"]) == 2 and reh["adaptive"]["stopped"] == "budget"
    assert core.status(s)["spent_today"]["usd"] == pytest.approx(2.0)


def test_wrong_combinations_are_refused(db, state):
    s = load_settings(dsn=db)
    assert core.rehearse(s, "select id from t", adapt=True, fractions=[0.1])["status"] == "error"
    for bad in (0, 1, 1.5, True, -1):
        res = core.rehearse(s, "select id from t", adapt=True, max_fraction=bad)
        assert res["status"] == "error" and "--max-fraction" in res["error"]


def test_cli_and_progress(db, state, capsys):
    from gulliver.cli import main

    assert main(["--dsn", db, "--json", "rehearse", "select id from t where r < 500", "--adaptive"]) == 0
    assert '"stopped": "reliable"' in capsys.readouterr().out
    calls = []
    core.rehearse(load_settings(dsn=db), "select k, count(*) from t group by k", adapt=True,
                  progress=lambda done, total, _: calls.append((done, total)))
    assert all(done < total for done, total in calls)
    assert adaptive.STEPS[0] == 0.01
