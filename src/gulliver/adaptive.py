"""Choose the next sample of a rehearsal from what the earlier ones showed, and say why it stopped.

The fixed ladder (1%, 3%, 10%) reads 14% of the table for every query. A filter that already returned 5,000 rows at
1% does not need the other 13%, and one that returned 2 rows at 10% needs more than 10%. After each rung there are
five reasons to stop:

  reliable      the range of the output rows is narrow enough, and the runtime is clearly inside or outside the limit
  small         the full result is small whatever the exact number is, and the runtime is clear
  cannot_tell   the query keeps or drops whole groups: no sample answers that, however large
  no_gain       a larger sample would hardly narrow the range, or the SQL does not show how the output grows
  max_fraction  the next step would read more than the caller allows

(The budget and the time limit stop the ladder as well; core.py handles those.)
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .extrapolate import WIDTH_HIGH, Fit, poisson_range

STEPS = (0.01, 0.03, 0.1, 0.2, 0.3, 0.5)
MAX_FRACTION = 0.3
MIN_GAIN = 0.8         # the next rung must shrink the range (on a log scale) to at most this share of itself


@dataclass(frozen=True)
class Choice:
    fraction: float | None     # None: stop
    code: str
    why: str


def width(fit: Fit) -> float:
    """high / low of a range; infinite when it starts at zero or has no end."""
    if fit.low is None or fit.high is None or fit.low <= 0:
        return 1.0 if fit.low is not None and fit.low == fit.high else math.inf
    return fit.high / fit.low


def rows_needed(target: float) -> int:
    """How many matching rows a sample must hold before their counting error alone gives a range this narrow."""
    n = 1
    while n < 10_000_000:
        low, high = poisson_range(n)
        if low > 0 and high / low <= target:
            return n
        n = n + 1 if n < 100 else int(n * 1.1)
    return n


def next_fraction(done: list[float], seen: list[float], rows: Fit, runtime: Fit, max_runtime_s: float,
                  max_fraction: float = MAX_FRACTION, target: float = WIDTH_HIGH, small_rows: int = 200) -> Choice:
    """`done` and `seen`: the fractions read so far and the output rows of each. `small_rows`: a result of at most
    this many rows fits in one answer, so its exact size changes no decision."""
    now = width(rows)
    clear = (runtime.high is not None and runtime.high <= max_runtime_s
             or runtime.low is not None and runtime.low > max_runtime_s)
    if not rows.reliable and clear:
        return Choice(None, "cannot_tell", "no sample can tell how many groups pass, so reading more does not help")
    if now <= target * (1 + 1e-9) and clear:
        return Choice(None, "reliable", f"the range of the output rows is narrow enough (x{now:.2f} from low to high) "
                                        "and the runtime is clear of the limit")
    if rows.high is not None and rows.high <= small_rows and clear:
        return Choice(None, "small", f"the full result has at most about {rows.high:,.0f} rows, and the runtime is "
                                     "clear of the limit")
    if rows.method == "power_law" and len(done) >= 3 and done[-1] >= 0.1 and clear:
        return Choice(None, "no_gain", "the SQL does not show how the output grows, and a larger sample would not settle "
                                       "that")
    ahead = [f for f in STEPS if f > done[-1] * 1.0001 and f <= max_fraction * 1.0001]
    if not ahead:
        return Choice(None, "max_fraction", f"the next step would read more than {max_fraction:.0%} of the data")
    if rows.method == "counting" and now > target:
        # the counting error is known before the rung runs, so go straight to a step that is large enough
        per_whole = rows.value or 0.0
        if not per_whole:
            if done[-1] >= 0.1:
                return Choice(None, "no_gain", f"nothing matched in {done[-1]:.0%} of the data; the range says how "
                                               "much can still be there")
            return Choice(next((f for f in ahead if f >= 0.1), ahead[-1]), "next", "nothing matched yet")
        wanted = rows_needed(target) / per_whole
        step = next((f for f in ahead if f >= wanted), ahead[-1])
        low, high = poisson_range(per_whole * step)
        after = high / low if low > 0 else math.inf
        if math.isfinite(now) and math.log(max(after, 1.0)) > MIN_GAIN * math.log(now):
            return Choice(None, "no_gain", f"even {step:.0%} of the data would hardly narrow the range (now x{now:.1f})")
        return Choice(step, "next", f"about {rows_needed(target)} matching rows are needed and {seen[-1]:,.0f} were seen")
    return Choice(ahead[0], "next", "the range is still too wide" if now > target else
                  "the runtime is still too close to the limit to call")
