"""The range of predicted output rows comes from what was counted, not from a fixed factor."""

from __future__ import annotations

import math

import duckdb
import pytest

from gulliver import core
from gulliver.config import load_settings
from gulliver.extrapolate import confidence_of, fit_counting, fit_keys, fit_output_rows, poisson_range

LADDER = [0.01, 0.03, 0.1]


@pytest.mark.parametrize(("count", "low", "high"), [(1, 0.025, 5.57), (10, 4.80, 18.39), (100, 81.36, 121.63)])
def test_poisson_range_matches_the_exact_table(count, low, high):
    got = poisson_range(count)
    assert got[0] == pytest.approx(low, abs=0.05) and got[1] == pytest.approx(high, rel=0.01)


def test_nothing_found_does_not_mean_nothing_there():
    fit = fit_counting("output_rows", LADDER, [0, 0, 0])
    assert fit.value == 0 and fit.low == 0 and 30 < fit.high < 45
    assert fit.confidence == "low" and "does not prove" in fit.notes[0]


def test_few_matches_are_never_high_confidence():
    # on a straight line, so the fitted curve called this `high` with a range of 112-240
    fit = fit_output_rows(LADDER, [2, 5, 16], "linear")
    assert fit.value == pytest.approx(160) and fit.confidence != "high"
    assert fit.low < 100 and fit.high > 250


def test_many_matches_give_a_tight_range():
    fit = fit_output_rows(LADDER, [1000, 3000, 10_000], "linear")
    assert fit.value == pytest.approx(100_000) and fit.confidence == "high"
    assert fit.high / fit.low < 1.05


def test_a_join_keeps_at_least_the_high_band_and_widens_when_rungs_disagree():
    calm = fit_counting("output_rows", LADDER, [10_000, 30_000, 100_000], joins=True)
    assert calm.low == pytest.approx(700_000) and calm.high == pytest.approx(1_500_000)
    wild = fit_counting("output_rows", LADDER, [100, 90_000, 100_000], joins=True)
    assert wild.high / wild.low >= calm.high / calm.low


def test_groups_level_off():
    truth, per_key = 4000, 50
    seen = [truth * -math.expm1(per_key * math.log1p(-f)) for f in LADDER]
    fit = fit_keys("output_rows", LADDER, seen)
    assert fit.low <= truth <= fit.high and fit.confidence == "high"
    assert fit.value == pytest.approx(truth, rel=0.03)


def test_group_range_is_bounded_by_what_was_seen_and_by_the_last_slope():
    fit = fit_keys("output_rows", LADDER, [900, 2500, 7000])
    slope = (7000 - 2500) / 0.07
    assert fit.low >= 7000
    assert fit.high <= 7000 + slope * 0.9 * 1.1
    assert fit.low <= fit.value <= fit.high


@pytest.mark.parametrize("values", [[0, 0, 0], [5, 5, 5], [1, 1, 2], [3, 2, 3], [12, 12, 13]])
def test_group_fit_survives_small_and_flat_input(values):
    fit = fit_keys("output_rows", LADDER, values)
    assert fit.low <= fit.value <= fit.high and all(map(math.isfinite, (fit.low, fit.value, fit.high)))


def test_one_or_two_rungs_still_give_an_answer():
    for n in (1, 2):
        fit = fit_keys("output_rows", LADDER[-n:], [40, 90][-n:])
        assert fit.low <= fit.value <= fit.high


def test_unknown_growth_is_never_high_and_covers_a_fixed_part_plus_a_growing_part():
    values = [20_000 + 80_000 * f for f in LADDER]        # UNION ALL of a full table and a sampled one: 100,000
    fit = fit_output_rows(LADDER, values, "unknown")
    assert fit.low <= 100_000 <= fit.high and fit.confidence != "high"
    levelling = [10_000 * (1 - (1 - f) ** 15) for f in LADDER]     # EXISTS with 15 matches per row: 10,000
    fit = fit_output_rows(LADDER, levelling, "unknown")
    assert fit.low <= 10_000 <= fit.high and fit.confidence != "high"


def test_output_that_shrinks_with_more_data_can_end_anywhere_below_the_last_rung():
    fit = fit_output_rows(LADDER, [2905, 2710, 2197], "unknown")      # NOT EXISTS: 92 rows are left at 100%
    assert fit.low <= 92 <= fit.high == 2197 and fit.confidence == "low"


def test_limit_caps_every_prediction():
    full = fit_output_rows(LADDER, [100, 100, 100], "linear", limit=100)
    assert (full.value, full.low, full.high, full.confidence) == (100, 100, 100, "high")
    part = fit_output_rows(LADDER, [2, 4, 11], "linear", limit=100)
    assert part.value == 100 and part.low < 100 and part.high == 100
    groups = fit_output_rows(LADDER, [0, 0, 0], "threshold", limit=10)
    assert groups.value is None and (groups.low, groups.high) == (0.0, 10.0)


def test_block_samples_keep_the_fixed_band_or_wider():
    fit = fit_output_rows(LADDER, [2, 5, 16], "linear", row_sample=False)
    assert fit.method == "power_law"
    assert fit.low <= fit.value * 0.7 and fit.high >= fit.value * 1.5 and fit.confidence != "high"


def test_groups_level_off_in_a_block_sample_too_but_never_with_high_confidence():
    seen = [4000 * -math.expm1(50 * math.log1p(-f)) for f in LADDER]
    fit = fit_output_rows(LADDER, seen, "keys", row_sample=False)
    assert fit.method == "key_growth" and fit.confidence == "medium"
    assert fit.low <= 4000 <= fit.high and fit.value == pytest.approx(4000, rel=0.03)


def test_confidence_is_the_width_of_the_range():
    assert confidence_of(10, 10) == "high" and confidence_of(0, 5) == "low" and confidence_of(None, 5) == "low"
    assert confidence_of(70, 150) == "high" and confidence_of(50, 200) == "medium" and confidence_of(50, 210) == "low"


@pytest.fixture(scope="module")
def groups_db(tmp_path_factory):
    path = str(tmp_path_factory.mktemp("ranges") / "g.duckdb")
    con = duckdb.connect(path)
    con.execute("create table t as select i as id, hash(i) % 4000 as k, hash(i * 3) % 1000 as r from range(200000) x(i)")
    con.close()
    return path


def test_distinct_is_not_overpredicted_with_high_confidence(groups_db, state):
    pred = core.rehearse(load_settings(dsn=groups_db), "select distinct k from t")["prediction"]["output_rows"]
    assert pred["low"] <= 4000 <= pred["high"] and pred["method"] == "key_growth"


def test_having_says_it_cannot_tell(groups_db, state):
    reh = core.rehearse(load_settings(dsn=groups_db), "select k, count(*) from t group by k having count(*) > 60")
    pred = reh["prediction"]["output_rows"]
    assert pred["value"] is None and pred["reliable"] is False and pred["confidence"] == "none"
    assert reh["status"] == "warn" and reh["confidence"] == "low"
    assert any("cannot be extrapolated" in w for w in reh["warnings"])


def test_a_rehearsal_that_cannot_tell_does_not_break_run_receipt_or_calibration(groups_db, state):
    from gulliver.calibration import calibration

    settings = load_settings(dsn=groups_db)
    sql = "select k, count(*) from t group by k having count(*) > 60"
    core.rehearse(settings, sql)
    done = core.run(settings, sql)
    assert done["status"] in ("ok", "warn") and "rows" not in done["predicted_vs_actual"]
    assert core.get_receipt(settings, done["receipt_id"])["status"] == "ok"
    assert calibration(settings)["metrics"]["rows"] == {}
