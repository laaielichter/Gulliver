"""Predict the full run from small rehearsals.

Each metric m (runtime, output rows, bytes) is measured at sample fractions f and fitted
to a power law  m(f) = a * f^k  in log-log space. The prediction for the full run is m(1) = a.

The exponent k is the useful part:
  k ~ 1   grows with the data (a scan, a filter, a key join against a full table)
  k ~ 0   flat (an aggregate to a fixed number of groups)
  k > 1.3 grows faster than the data: a join that multiplies rows, a sort, or a join where
          both sides were sampled (each side at f gives f^2 matches) -> treat with care
Runtime gets a fixed per-query overhead removed first (measured with a trivial query), so
small rungs do not make big runs look cheap.
"""

from __future__ import annotations

import math
from dataclasses import asdict, dataclass, field

BANDS = {"high": (0.7, 1.5), "medium": (0.5, 2.0), "low": (0.25, 4.0)}
LINEAR = (0.7, 1.3)


@dataclass
class Fit:
    metric: str
    value: float | None
    low: float | None
    high: float | None
    exponent: float | None
    confidence: str            # high | medium | low | none
    points: int
    r2: float | None = None
    notes: list[str] = field(default_factory=list)
    method: str = "power_law"  # power_law | counting | key_growth | fixed | none
    reliable: bool = True      # False: the sample cannot say what the full run does; do not use the value

    def as_dict(self) -> dict:
        out = asdict(self)
        for key in ("value", "low", "high"):
            if out[key] is not None:
                out[key] = _round(out[key])
        if out["exponent"] is not None:
            out["exponent"] = round(out["exponent"], 2)
        if out["r2"] is not None:
            out["r2"] = round(out["r2"], 3)
        if out["reliable"]:
            del out["reliable"]
        if not out["notes"]:
            del out["notes"]
        return out


def _round(x: float) -> float:
    if x == 0 or not math.isfinite(x):
        return x
    digits = max(0, 3 - int(math.floor(math.log10(abs(x)))))
    return round(x, min(digits, 6))


def _linfit(xs: list[float], ys: list[float]) -> tuple[float, float, float | None]:
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx == 0:
        return my, 0.0, None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys, strict=False))
    slope = sxy / sxx
    intercept = my - slope * mx
    if n < 3:
        return intercept, slope, None
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys, strict=False))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 0 else 1.0
    return intercept, slope, r2


def fit_power_law(metric: str, fractions: list[float], values: list[float | None],
                  target: float = 1.0, offset: float = 0.0) -> Fit:
    """Fit m(f) = offset + a * f^k on the points where m > offset and predict m(target)."""
    pts = [(f, v - offset) for f, v in zip(fractions, values, strict=False)
           if v is not None and f > 0 and (v - offset) > 0]
    notes: list[str] = []
    if not pts:
        if any(v is not None for v in values):
            nonnull = [v for v in values if v is not None]
            if nonnull and max(nonnull) <= offset:
                # Everything was at or below the overhead: nothing measurable grows.
                return Fit(metric, offset, offset, offset * 2 if offset else None, 0.0, "low", 0,
                           notes=["All rungs were too small to measure; the full run may still be slow."])
        return Fit(metric, None, None, None, None, "none", 0, notes=["No usable measurements."])

    if len(pts) == 1:
        f, v = pts[0]
        value = offset + v * (target / f)
        lo, hi = BANDS["low"]
        return Fit(metric, value, offset + v * (target / f) * lo, offset + v * (target / f) * hi, 1.0, "low", 1,
                   notes=["Only one usable rung; assumed linear growth."])

    xs = [math.log(f) for f, _ in pts]
    ys = [math.log(v) for _, v in pts]
    intercept, k, r2 = _linfit(xs, ys)
    predicted = math.exp(intercept + k * math.log(target))

    # Sub-linear growth (aggregations) extrapolates safely; super-linear growth does not.
    if len(pts) >= 3 and r2 is not None and r2 >= 0.9:
        confidence = "high" if k <= LINEAR[1] else "medium"
    elif len(pts) >= 2 and (r2 is None or r2 >= 0.6):
        confidence = "medium" if k <= LINEAR[1] else "low"
    else:
        confidence = "low"
        notes.append("The rungs do not line up well (noisy measurements).")

    if k > 1.3:
        notes.append(f"Grows faster than the data (exponent {k:.2f}). Likely a join that multiplies rows, a big "
                     "sort, or a join where both sides were sampled. The full run can be much bigger.")
    elif k < 0.3 and metric == "output_rows":
        notes.append("Output barely grows with the data (typical for aggregations).")

    lo, hi = BANDS[confidence]
    return Fit(metric, offset + predicted, offset + predicted * lo, offset + predicted * hi, k, confidence,
               len(pts), r2, notes)


# -- output rows, when the query itself tells how they grow (see shape.py) --------------------------------
Z = 1.96                          # two-sided 95%
WIDTH_HIGH = BANDS["high"][1] / BANDS["high"][0]        # high / low of the range at each confidence level
WIDTH_MEDIUM = BANDS["medium"][1] / BANDS["medium"][0]


def poisson_range(count: float) -> tuple[float, float]:
    """The 95% range of the expected count behind an observed count (Wilson-Hilferty approximation).
    Zero seen still allows about 3.7 expected."""
    n = max(0.0, count)
    low = n * max(0.0, 1 - 1 / (9 * n) - Z / (3 * math.sqrt(n))) ** 3 if n else 0.0
    m = n + 1
    return low, m * (1 - 1 / (9 * m) + Z / (3 * math.sqrt(m))) ** 3


def confidence_of(low: float | None, high: float | None) -> str:
    """The label that belongs to a range: how far apart its ends are, relative to each other."""
    if low is None or high is None:
        return "low"
    if high == low:
        return "high"
    if low <= 0:
        return "low"
    width = high / low
    return "high" if width <= WIDTH_HIGH + 1e-9 else ("medium" if width <= WIDTH_MEDIUM + 1e-9 else "low")


def fit_counting(metric: str, fractions: list[float], values: list[float], joins: bool = False) -> Fit:
    """Predict a count that is a sum over independently sampled rows.

    The largest rung over its fraction is unbiased. The range is the counting error of that rung. After a join
    one sampled row can bring many output rows at once, so the output is not a plain count: then the rungs'
    disagreement widens the range, and it is never narrower than the `high` band."""
    f, n = fractions[-1], float(values[-1])
    value = n / f
    notes: list[str] = []
    spread = 1.0
    if joins and value > 0 and len(values) > 1:
        misses = [(v - value * x) ** 2 / (value * x) for x, v in zip(fractions[:-1], values[:-1], strict=True)]
        spread = max(1.0, sum(misses) / len(misses))
    low, high = (bound * spread / f for bound in poisson_range(n / spread))
    if joins and value > 0:
        low, high = min(low, value * BANDS["high"][0]), max(high, value * BANDS["high"][1])
    low = max(low, n)      # these rows were seen, and the full data holds the sample
    if n == 0:
        notes.append(f"No rows matched in {f:.0%} of the data. That does not prove there are none: up to about "
                     f"{high:,.0f} rows are still possible.")
    elif n < 20:
        notes.append(f"Only {n:,.0f} matching rows were seen in {f:.0%} of the data (a rare event), so the range is "
                     "wide. A larger fraction narrows it.")
    return Fit(metric, value, low, high, 1.0, confidence_of(low, high), len(values), notes=notes, method="counting")


def _growth(x: float, a: float) -> float:
    """Share-free growth curve of the number of distinct keys after x rows per key (up to a constant).

    `a` is how evenly rows are spread over keys: inf is perfectly even (1 - e^-x), small is skewed, 0 is a log
    curve and between -1 and 0 it follows a power law, as with long-tailed ids. (The extended negative binomial of
    species counting, Efron & Thisted 1976.)"""
    if math.isinf(a):
        return -math.expm1(-x)
    if a == 0:
        return math.log1p(x)
    if a > 0:
        return -math.expm1(-a * math.log1p(x / a))
    return math.expm1(-a * math.log1p(x))


MODEL_ERROR = 0.03                # no key distribution follows a formula exactly
EVENNESS = (math.inf, 8.0, 3.0, 1.5, 0.8, 0.4, 0.15, 0.0, -0.2, -0.4, -0.6, -0.8, -0.95)


def _even_rest(fractions: list[float], values: list[float]) -> float:
    """d(1) for d(f) = known + rest * (1 - e^(-c f)) drawn through the last three rungs."""
    (f1, f2, f3), (d1, d2, d3) = fractions, values
    if d3 <= d2 or d2 <= d1:
        return float(d3)
    ratio = (d3 - d2) / (d2 - d1)

    def step_ratio(c: float) -> float:
        return math.exp(-c * (f2 - f1)) * math.expm1(-c * (f3 - f2)) / math.expm1(-c * (f2 - f1))

    low, high = 1e-6, 5000.0
    if ratio >= step_ratio(low):        # no levelling off measured yet: straight on from the last rung
        return d3 + (d3 - d2) / (f3 - f2) * (1 - f3)
    for _ in range(80):
        mid = math.sqrt(low * high)
        low, high = (mid, high) if step_ratio(mid) > ratio else (low, mid)
    rest = (d3 - d2) / -math.expm1(-low * (f3 - f2))      # keys still unseen at f2
    return d3 + rest * (math.exp(-low * (f3 - f2)) - math.exp(-low * (1 - f2)))


def fit_keys(metric: str, fractions: list[float], values: list[float]) -> Fit:
    """Predict the number of groups or distinct values in the full data.

    Every curve that explains the rungs about as well as the best one counts, and the range spans all of them.
    Two things hold whatever the data looks like and always bound it: the full data has at least the keys that
    were seen, and new keys arrive ever more slowly, so the last measured slope is the steepest it can still be."""
    seen = float(max(values))
    f = fractions[-1]
    if len(values) < 3 or seen == 0:
        high = poisson_range(values[-1])[1] / f
        value = min(high, max(seen, values[-1] / f if len(values) < 2 else fit_power_law(metric, fractions,
                                                                                       values).value or 0.0))
        exponent = fit_power_law(metric, fractions, values).exponent
        return Fit(metric, value, seen, high, exponent, confidence_of(seen, high), len(values), method="key_growth",
                   notes=["Too few keys or rungs to see how the number of groups levels off."])
    noise = [max(v, 1.0) * 1.0 + (0.004 * v) ** 2 for v in values]
    curves: list[tuple[float, float]] = []       # (misfit, prediction)
    for a in EVENNESS:
        for step in range(141):                  # rows per key in the full data: 0.001 to 10,000
            c = 10 ** (-3 + step * 0.05)
            shape = [_growth(c * x, a) for x in fractions]
            scale = (sum(g * v / s for g, v, s in zip(shape, values, noise, strict=True))
                     / sum(g * g / s for g, s in zip(shape, noise, strict=True)))
            misfit = sum((v - scale * g) ** 2 / s for g, v, s in zip(shape, values, noise, strict=True))
            curves.append((misfit, scale * _growth(c, a)))
    best, value = min(curves)
    close = [p for m, p in curves if m <= best + Z * Z]
    # Real tables have a finite set of keys, which a curve through the first 10% cannot see. The fewest keys that
    # still fit are the ones seen plus an evenly spread rest, so that reading is always inside the range.
    fewest = _even_rest(fractions[-3:], values[-3:])
    value = math.sqrt(value * fewest)
    close = [p * m for p in (*close, fewest) for m in (1 - MODEL_ERROR, 1 + MODEL_ERROR)]
    slope = (values[-1] - values[-2]) / (f - fractions[-2])
    slack = Z * math.sqrt(values[-1] + values[-2]) / (f - fractions[-2])
    steepest = values[-1] + max(0.0, slope + slack) * (1 - f)
    low, high = max(seen, min(close)), max(seen, min(max(close), steepest))
    value = min(max(value, low), high)
    exponent = math.log(value / values[-1]) / math.log(1 / f) if values[-1] else None
    notes = []
    if exponent is not None and exponent < 0.3:
        notes.append("Grouped result: the number of groups levels off as the data grows.")
    elif high / low > WIDTH_HIGH:
        notes.append("Grouped result that is still finding new groups at the largest rung; a larger fraction "
                     "narrows the range.")
    return Fit(metric, value, low, high, exponent, confidence_of(low, high), len(values), notes=notes,
               method="key_growth")


def _allow_for_unknown_shape(fit: Fit, fractions: list[float], values: list[float]) -> None:
    """The SQL does not say how the output grows, so three points on a neat curve prove little: a fixed part plus
    a growing part (UNION ALL) and a part that levels off (EXISTS) look alike at 10%. Read the rungs as a curve, as
    a straight line from the last two and as a count that levels off; cover all of them, and never call it `high`."""
    if fit.value is None or fit.high is None or fit.low is None or len(values) < 2 or not values[-1]:
        return
    if values[-1] + Z * math.sqrt(values[-1] + values[0]) < values[0]:
        fit.low, fit.high, fit.confidence = 0.0, float(values[-1]), "low"
        fit.value = min(fit.value, fit.high)
        fit.notes.append("The output gets smaller as more data is read (for example NOT EXISTS): the full run returns "
                         "at most what the largest rung did, and possibly nothing.")
        return
    slope = (values[-1] - values[-2]) / (fractions[-1] - fractions[-2])
    line = values[-1] + max(0.0, slope) * (1 - fractions[-1])
    readings = [fit.value, line]
    if len(values) >= 3 and (fit.exponent or 0.0) < 1:
        readings.append(_even_rest(fractions[-3:], values[-3:]))
    lo, hi = BANDS["medium"]
    fit.low = min(fit.low, min(readings) * lo)
    fit.high = max(fit.high, max(readings) * hi)
    if (fit.exponent or 0.0) < 1:      # above 1 the curve is the one that sees the growth
        fit.value = math.sqrt(min(readings) * max(readings))
    label = confidence_of(fit.low, fit.high)
    fit.confidence = "medium" if label == fit.confidence == "medium" else "low"
    fit.notes.append("The SQL does not show how the output grows with the data, so the range covers a curve, "
                     "a straight line and a count that levels off.")


def fit_output_rows(fractions: list[float], values: list[float], kind: str, limit: int | None = None,
                    joins: bool = False, row_sample: bool = True) -> Fit:
    """Predict the output rows of the full run from the rungs and the shape of the query.

    `row_sample`: rows were sampled one by one (bernoulli). Block samples are lumpy in a way the counts do not
    show, so plain counts keep the fitted curve there and groups get at least the `medium` band. (Groups level off
    in a block sample too: a key is missed only when every block that holds it is.)"""
    metric = "output_rows"
    if kind == "single":
        fit = Fit(metric, 1.0, 1.0, 1.0, 0.0, "high", len(values), method="fixed",
                  notes=["An aggregate without GROUP BY always returns one row."])
    elif kind == "threshold":
        fit = Fit(metric, None, None, None, None, "none", len(values), method="none", reliable=False,
                  notes=["The query keeps or drops whole groups (HAVING, QUALIFY or a filter on a window function). "
                         "Groups are smaller in a sample, so the number that passes cannot be extrapolated."])
    elif kind == "linear" and row_sample:
        fit = fit_counting(metric, fractions, values, joins)
    elif kind == "keys":
        fit = fit_keys(metric, fractions, values)
        if not row_sample and fit.value and fit.low is not None and fit.high is not None:
            lo, hi = BANDS["medium"]
            fit.low = max(float(max(values)), min(fit.low, fit.value * lo))
            fit.high = max(fit.high, fit.value * hi)
            fit.confidence = min(fit.confidence, confidence_of(fit.low, fit.high), "medium",
                                 key=["none", "low", "medium", "high"].index)
    else:
        fit = fit_power_law(metric, fractions, values)
        if fit.value is not None and fit.high is None:
            fit.reliable = False
        elif fit.value and fit.low is not None and fit.exponent and fit.exponent >= 0.3:
            low, high = poisson_range(values[-1])       # few rows seen: the fixed band is too sure of itself
            if values[-1]:
                fit.low = min(fit.low, fit.value * low / values[-1])
                fit.high = max(fit.high or 0.0, fit.value * high / values[-1])
                fit.confidence = min(fit.confidence, confidence_of(fit.low, fit.high),
                                     key=["none", "low", "medium", "high"].index)
        if kind == "unknown":
            _allow_for_unknown_shape(fit, fractions, values)
    if limit is not None:
        if fit.value is None:
            fit.low, fit.high = 0.0, float(limit)
        elif max(values) >= limit and kind in ("linear", "keys"):
            fit.value = fit.low = fit.high = float(limit)
            fit.exponent, fit.confidence, fit.method = 0.0, "high", "fixed"
            fit.notes = [f"A sample already fills the LIMIT of {limit:,} rows."]
        else:
            fit.value = min(fit.value, float(limit))
            fit.low = min(fit.low or 0.0, float(limit))
            fit.high = min(fit.high, float(limit)) if fit.high is not None else float(limit)
    return fit


def overall_confidence(fits: list[Fit]) -> str:
    order = ["none", "low", "medium", "high"]
    used = [f.confidence for f in fits if f.confidence != "none"]
    if not used:
        return "none"
    return min(used, key=order.index)
