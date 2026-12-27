"""Measure how good the rehearsal's prediction of the number of output rows is.

    python bench/rehearsal_accuracy.py --split dev
    python bench/rehearsal_accuracy.py --split test --json

Builds synthetic DuckDB tables, rehearses each query with the default 1% / 3% / 10% ladder, runs the full query
for the truth and compares. Two splits use different data, different constants and different seeds: rules are
tuned on `dev` only, `test` is for reporting. Everything is local, seeded and free.

Reported per category:
  refused   cases where Gulliver said the rows cannot be predicted from a sample (left out of the columns below)
  cover     share of the other cases where low <= truth <= high (the range did its job)
  high_cov  the same, only for predictions that said "high" confidence
  med_err   median of |predicted - truth| / truth, on cases with truth > 0
  p95_err   95th percentile of the same
  width     median of high / low, so a range cannot win by being huge
  read      mean share of the sampled table that all rungs together read
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import tempfile
from pathlib import Path

import duckdb

SPLITS = {
    "dev": {"salt": 7, "sizes": [50_000, 200_000, 1_000_000], "seeds": [1, 2, 3, 4, 5],
            "rare": [4000, 25_000], "common": [3, 40], "keys": [0.02, 0.3], "having": 40, "limit": 100},
    "test": {"salt": 1009, "sizes": [80_000, 400_000, 1_500_000], "seeds": [11, 12, 13, 14, 15, 16, 17],
             "rare": [2500, 9000, 40_000], "common": [2, 15, 120], "keys": [0.01, 0.1, 0.5], "having": 30,
             "limit": 250, "extra": "test"},
    # made after `test` had been looked at once and had shown that UNION ALL and EXISTS were still too sure
    "fresh": {"salt": 50_021, "sizes": [60_000, 300_000, 2_000_000], "seeds": [21, 22, 23, 24, 25],
              "rare": [3300, 15_000], "common": [4, 60], "keys": [0.04, 0.2], "having": 25, "limit": 40,
              "extra": "fresh"},
}


def build(path: str, rows: int, cfg: dict) -> None:
    salt, users = cfg["salt"], max(100, rows // 20)
    con = duckdb.connect(path)
    con.execute(f"""CREATE TABLE users AS SELECT i AS user_id, hash(i + {salt}) % 200 AS country_id
                    FROM range({users}) t(i)""")
    # u is uniform in [0,1): `skewed` puts most rows on a few keys, as real customers and products do
    con.execute(f"""CREATE TABLE events AS
        SELECT i AS event_id, hash(i * 31 + {salt}) % {users} AS user_id,
               CAST(floor({users} * pow((hash(i * 17 + {salt}) % 1000000) / 1000000.0, 4)) AS BIGINT) AS skewed_id,
               hash(i * 13 + {salt}) % 1000000 AS r, hash(i * 5 + {salt}) % 12 AS kind,
               round((hash(i * 11 + {salt}) % 10000) / 100.0, 2) AS amount,
               DATE '2024-01-01' + CAST(i * 730 // {rows} AS INTEGER) AS day
        FROM range({rows}) t(i)""")
    con.close()


def queries(rows: int, cfg: dict) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    for n in cfg["common"]:
        out.append(("filter", f"select event_id, amount from events where r % {n} = 0"))
    for n in cfg["rare"]:
        out.append(("rare filter", f"select event_id, amount from events where r % {n} = 1"))
    out.append(("rare filter", "select event_id from events where event_id = 12345"))
    out.append(("empty", "select event_id from events where amount < 0"))
    out.append(("key join", "select e.event_id, u.country_id from events e join users u on e.user_id = u.user_id "
                            "where u.country_id < 20"))
    out.append(("rare join", "select e.event_id from events e join users u on e.user_id = u.user_id "
                             f"where u.country_id = 3 and e.r % {cfg['rare'][0] // 100} = 0"))
    out.append(("self-join", "select a.event_id from events a join events b on a.user_id = b.user_id"))
    if rows <= 80_000:
        out.append(("skewed join", "select a.event_id from events a join events b on a.skewed_id = b.skewed_id "
                                   "where b.kind = 1"))
    out.append(("skewed join", "select e.event_id from events e join (select skewed_id, kind from events "
                               "where r % 50 = 0) s on e.skewed_id = s.skewed_id"))
    out.append(("few groups", "select kind, count(*) from events group by kind"))
    out.append(("few groups", "select day, sum(amount) from events group by day"))
    for share in cfg["keys"]:
        keys = max(10, int(rows * share))
        out.append(("many groups", f"select r % {keys} as k, count(*) from events group by 1"))
        out.append(("distinct", f"select distinct r % {keys} as k from events"))
    out.append(("skewed groups", "select skewed_id, count(*) from events group by skewed_id"))
    out.append(("having", f"select user_id, count(*) from events group by user_id having count(*) > {cfg['having']}"))
    out.append(("limit", f"select event_id from events where kind = 2 order by amount desc limit {cfg['limit']}"))
    if cfg.get("extra") == "test":     # forms that the dev split does not have, so nothing could be tuned on them
        out += [
            ("two-column groups", "select user_id, kind, count(*) from events group by user_id, kind"),
            ("two-column groups", "select day, kind, sum(amount) from events where r % 3 = 0 group by day, kind"),
            ("left join", "select e.event_id, u.user_id from events e left join users u "
                          "on e.user_id = u.user_id and u.country_id < 50"),
            ("right side of left join", "select u.user_id, e.event_id from users u left join events e "
                                        "on e.user_id = u.user_id and e.kind = 4"),
            ("anti join", "select e.event_id from events e where not exists "
                          "(select 1 from users u where u.user_id = e.user_id and u.country_id < 100)"),
            ("users with an event", "select user_id from users u where exists "
                                    "(select 1 from events e where e.user_id = u.user_id and e.kind = 0)"),
            ("cte filter", "with c as (select event_id, amount, kind from events where amount > 90) "
                           "select event_id from c where kind in (1, 2)"),
            ("latest row per key", "select * from (select *, row_number() over (partition by user_id "
                                   "order by event_id desc) as rn from events) where rn = 1"),
            ("union all", "select event_id from events where kind = 1 union all select user_id from users"),
            ("one number", "select count(*), sum(amount) from events where kind = 3"),
            ("groups of a join", "select u.country_id, count(*) from events e join users u using (user_id) group by 1"),
        ]
    if cfg.get("extra") == "fresh":
        out += [
            ("union all", "select event_id, kind from events where kind < 3 union all "
                          "select user_id, country_id from users where country_id < 100"),
            ("users with an event", "select u.user_id from users u where u.user_id in "
                                    "(select user_id from events where kind in (1, 2, 3))"),
            ("users without an event", "select user_id from users u where not exists "
                                       "(select 1 from events e where e.user_id = u.user_id and e.kind < 2)"),
            ("full join", "select u.user_id, e.event_id from users u full join events e "
                          "on e.user_id = u.user_id and e.kind = 7"),
            ("groups of groups", "select n, count(*) from (select user_id, count(*) as n from events group by user_id) "
                                 "group by n"),
            ("inner limit", "select user_id, count(*) from (select user_id from events where kind = 5 limit 3000) "
                            "group by user_id"),
            ("month groups", "select date_trunc('month', day) as m, user_id % 50 as b, count(*) from events group by 1, 2"),
            ("skewed distinct", "select distinct skewed_id, kind from events where amount < 50"),
            ("join on an expression", "select e.event_id from events e join users u on u.user_id % 500 = e.kind"),
        ]
    return out


def summarize(cases: list[dict]) -> dict:
    everything = cases
    total, cases = len(cases), [c for c in cases if c["predicted"] is not None]
    read = statistics.mean(c.get("read", 0.14) for c in everything)
    errors = sorted(abs(c["predicted"] - c["truth"]) / c["truth"] for c in cases
                    if c["truth"])
    sure = [c for c in cases if c["confidence"] == "high"]
    widths = [c["high"] / c["low"] for c in cases if c["low"] and c["high"]]
    return {"cases": total, "refused": total - len(cases),
            "cover": sum(c["hit"] for c in cases) / len(cases) if cases else None,
            "said_high": len(sure), "high_cov": sum(c["hit"] for c in sure) / len(sure) if sure else None,
            "med_err": statistics.median(errors) if errors else None,
            "p95_err": errors[min(len(errors) - 1, math.ceil(0.95 * len(errors)) - 1)] if errors else None,
            "width": statistics.median(widths) if widths else None, "read": read}


def measure(split: str, adapt: bool = False) -> list[dict]:
    from gulliver import core
    from gulliver.config import load_settings

    cfg, cases = SPLITS[split], []
    with tempfile.TemporaryDirectory() as tmp:
        os.environ["GULLIVER_HOME"] = str(Path(tmp) / "state")
        for rows in cfg["sizes"]:
            db = str(Path(tmp) / f"bench_{rows}.duckdb")
            build(db, rows, cfg)
            settings = load_settings(dsn=db)
            for category, sql in queries(rows, cfg):
                con = duckdb.connect(db, read_only=True)
                truth = con.execute(f"select count(*) from ({sql})").fetchone()[0]
                con.close()
                for seed in cfg["seeds"]:
                    res = core.rehearse(settings, sql, seed=seed, **({"adapt": True} if adapt else {}))
                    pred = (res.get("prediction") or {}).get("output_rows")
                    if pred is None:
                        raise SystemExit(f"no prediction: {res.get('error') or res.get('next_step')}\n{sql}")
                    low, high = pred["low"], pred["high"]
                    if high is None:         # no upper end given: only the value itself can be right
                        high = pred["value"]
                    cases.append({"rows": rows, "category": category, "sql": sql, "seed": seed, "truth": truth,
                                  "predicted": pred["value"], "low": low, "high": high,
                                  "confidence": pred["confidence"],
                                  "rungs": [r["output_rows"] for r in res["rungs"]],
                                  "read": sum(r["fraction"] for r in res["rungs"]),
                                  "stopped": (res.get("adaptive") or {}).get("stopped"),
                                  "hit": low is not None and high is not None and low <= truth <= high})
    return cases


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--split", choices=sorted(SPLITS), default="dev")
    parser.add_argument("--adaptive", action="store_true", help="rehearse with adaptive steps instead of the ladder")
    parser.add_argument("--json", action="store_true", help="print every case as JSON instead of the table")
    args = parser.parse_args()
    cases = measure(args.split, args.adaptive)
    if args.json:
        print(json.dumps(cases))
        return
    groups = {c["category"]: [x for x in cases if x["category"] == c["category"]] for c in cases}
    print(f"split {args.split}: {len(cases)} rehearsals\n")
    print("| Category | Cases | Refused | In range | Said high | High in range | Median error | p95 error | Width | Read |")
    print("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")
    for name, group in [*groups.items(), ("all", cases)]:
        s = summarize(group)
        pct = [f"{s[k]:.1%}" if s[k] is not None else "-" for k in ("cover", "high_cov", "med_err", "p95_err")]
        width = f"x{s['width']:.1f}" if s["width"] else "-"
        cells = [name, s["cases"], s["refused"], pct[0], s["said_high"], *pct[1:], width, f"{s['read']:.1%}"]
        print("| " + " | ".join(str(c) for c in cells) + " |")


if __name__ == "__main__":
    main()
