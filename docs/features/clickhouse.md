# ClickHouse

```bash
pip install "gulliver-mcp[clickhouse]"
export CLICKHOUSE_PASSWORD=...
gulliver --dsn "clickhouse://user@host:8443/db?secure=true" inspect
```

## What works, and how it was checked

| | Status |
|---|---|
| `inspect`, `lint`, `preflight`, `rehearse`, `run`, receipts, budgets | LIVE TESTED in CI on ClickHouse 25.8 |
| `check`, `diff`, `profile`, `verify-answer` | LIVE TESTED in CI on ClickHouse 25.8. `verify-answer` needs 25.8 or newer (correlated subqueries); older servers get `not_checked` |
| Loop guard (did the tables change?) | LIVE TESTED for MergeTree tables; other tables give no signal |
| Time limit and cancelling on the server | LIVE TESTED (`max_execution_time`, `KILL QUERY ... SYNC`) |
| Money for ClickHouse Cloud (`usd_per_hour` x runtime) | PARTIAL: the arithmetic is tested, not a Cloud bill |
| Replicated, Distributed and Cloud (SharedMergeTree) tables | EXPERIMENTAL: not tested |
| `fix` and `autofix`, `incremental`, `explain` plans, `top` from the server's query log | UNSUPPORTED |

## How it differs from the other engines

**Estimate.** `EXPLAIN ESTIMATE` gives the rows that are left after partitions and the primary index. Gulliver
multiplies them by the size of the columns that the query names. Tables with small ("compact") parts do not report
column sizes; then every column counts and the estimate is too high. It never knows the number of output rows:
rehearse for that.

**Sampling.** ClickHouse has no `TABLESAMPLE` for ordinary tables. Gulliver picks rows by a hash of their position:
per row for tables under a million rows, per block of 8,192 rows above that, which really reads less. The same seed
gives the same sample until parts merge. Views, Distributed and Memory tables have no positions: there every row gets
its own chance and the sample does not repeat.

**Safety.** ClickHouse's `readonly` setting still allows `file()`, `url()`, `s3()`, `remote()` and similar table
functions. Gulliver refuses every table function that is not on a short list of harmless ones (`numbers`, `values`,
`generateRandom`, ...). It also refuses a `SETTINGS` clause, because that could lift the time limit. A human can add a
function with `allow_functions`.

**Outer joins.** ClickHouse fills missing values with `0` and `''` instead of `NULL`. Your own queries keep that
behaviour. The queries that Gulliver writes itself run with `join_use_nulls = 1`, otherwise `diff` would miss rows.

**Rewrites.** "Same rows" is a promise that has only been proven on the other engines, so none is offered here yet.

## Run the tests yourself

```bash
pip install -e ".[dev,clickhouse]" chdb        # chdb is ClickHouse's own engine as a Python package (Linux, macOS)
python -m pytest -q tests/test_clickhouse_live.py
GULLIVER_TEST_CH_DSN=clickhouse://user@localhost:8123/db python -m pytest -q tests/test_clickhouse_live.py
```
