# Benchmarks

Only numbers that you can reproduce on your own machine, with the bad ones left in. No cloud account needed.

## How good is the predicted number of output rows?

`bench/rehearsal_accuracy.py` builds synthetic DuckDB tables (50,000 to 2,000,000 rows, even and skewed keys),
rehearses each query on the default 1% / 3% / 10% ladder, runs the full query for the truth and compares. "In range"
means low <= truth <= high.

```bash
python -m pip install -e ".[dev]"
python bench/rehearsal_accuracy.py --split test
python bench/rehearsal_accuracy.py --split fresh
```

Rules were tuned on the `dev` split only. `test` uses other data, other constants, other seeds and 11 query forms
that `dev` does not have, and was run once per version. It showed that `UNION ALL` and `EXISTS` were still called
`high` when they should not be. After that fix, `test` was no longer unseen, so a third split, `fresh`, was made with
new data and 9 more query forms and run once.

"Before" is 0.6.4. "refused" means Gulliver now answers that a sample cannot tell (`reliable: false`); those cases are
left out of the other columns.

### `test`, first run

| Category | Cases | In range before | after | "high" was right before | after | Median error before | after |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| filter | 63 | 98.4% | 96.8% | 97.6% of 42 | 96.8% of 63 | 5.2% | 0.9% |
| rare filter | 84 | 41.7% | 100.0% | 33.3% of 18 | 100.0% of 7 | 72.8% | 60.0% |
| empty | 21 | 100.0% | 100.0% | - | - | - | - |
| key join | 21 | 100.0% | 100.0% | 100.0% of 14 | 100.0% of 14 | 3.5% | 1.3% |
| rare join | 21 | 61.9% | 100.0% | 37.5% of 8 | - | 44.4% | 28.6% |
| self-join | 21 | 100.0% | 100.0% | 100.0% of 14 | 100.0% of 14 | 1.0% | 0.2% |
| skewed join | 28 | 100.0% | 100.0% | 100.0% of 14 | 100.0% of 14 | 5.5% | 1.2% |
| few groups | 42 | 100.0% | 100.0% | 100.0% of 28 | 100.0% of 21 | 0.0% | 0.0% |
| many groups | 63 | 66.7% | 100.0% | 60.0% of 35 | 100.0% of 38 | 66.1% | 1.0% |
| distinct | 63 | 42.9% | 100.0% | 0.0% of 28 | 100.0% of 38 | 94.5% | 1.0% |
| skewed groups | 21 | 100.0% | 100.0% | 100.0% of 21 | - | 17.5% | 16.1% |
| having | 21 | 0.0% | refused | - | - | 100.0% | - |
| limit | 21 | 85.7% | 100.0% | 100.0% of 14 | 100.0% of 21 | 0.0% | 0.0% |
| two-column groups | 42 | 83.3% | 100.0% | 81.1% of 37 | 100.0% of 19 | 10.1% | 2.8% |
| left join | 21 | 100.0% | 100.0% | 100.0% of 14 | 100.0% of 14 | 1.2% | 0.3% |
| right side of left join | 21 | 100.0% | 100.0% | - | - | 44.9% | 44.9% |
| anti join | 21 | 100.0% | 100.0% | 100.0% of 14 | 100.0% of 21 | 2.1% | 0.3% |
| users with an event | 21 | 33.3% | 33.3% | 0.0% of 14 | 0.0% of 14 | 72.4% | 72.4% |
| cte filter | 21 | 100.0% | 100.0% | 100.0% of 14 | 100.0% of 21 | 6.9% | 1.8% |
| latest row per key | 21 | 0.0% | refused | 0.0% of 14 | - | 331.9% | - |
| union all | 21 | 0.0% | 0.0% | 0.0% of 21 | 0.0% of 21 | 50.3% | 50.3% |
| one number | 21 | 100.0% | 100.0% | 100.0% of 21 | 100.0% of 21 | 0.0% | 0.0% |
| groups of a join | 21 | 100.0% | 100.0% | 100.0% of 15 | 100.0% of 21 | 0.0% | 0.0% |
| all | 721 | 72.0% | 94.6% | 71.0% of 400 | 90.3% of 382 | 19.7% | 1.6% |

### `fresh`, first run

| Category | Cases | In range before | after | "high" was right before | after | Median error before | after |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| filter | 30 | 100.0% | 100.0% | 100.0% of 20 | 100.0% of 30 | 6.5% | 1.2% |
| rare filter | 45 | 44.4% | 100.0% | 46.2% of 13 | 100.0% of 5 | 90.0% | 50.0% |
| empty | 15 | 100.0% | 100.0% | - | - | - | - |
| key join | 15 | 100.0% | 100.0% | 100.0% of 10 | 100.0% of 10 | 4.9% | 0.7% |
| rare join | 15 | 66.7% | 100.0% | 40.0% of 5 | 100.0% of 2 | 35.5% | 18.8% |
| self-join | 15 | 100.0% | 100.0% | 100.0% of 10 | 100.0% of 10 | 1.7% | 0.4% |
| skewed join | 20 | 100.0% | 100.0% | 100.0% of 10 | 100.0% of 10 | 2.8% | 1.1% |
| few groups | 30 | 100.0% | 100.0% | 100.0% of 20 | 100.0% of 15 | 0.0% | 0.0% |
| many groups | 30 | 0.0% | 96.7% | 0.0% of 20 | 100.0% of 15 | 271.4% | 5.0% |
| distinct | 30 | 0.0% | 96.7% | 0.0% of 20 | 100.0% of 15 | 271.4% | 5.0% |
| skewed groups | 15 | 100.0% | 100.0% | 100.0% of 15 | - | 12.0% | 17.2% |
| having | 15 | 0.0% | refused | - | - | 100.0% | - |
| limit | 15 | 100.0% | 100.0% | 100.0% of 15 | 100.0% of 15 | 0.0% | 0.0% |
| union all | 15 | 0.0% | 100.0% | 0.0% of 15 | - | 68.1% | 43.6% |
| users with an event | 15 | 0.0% | 100.0% | 0.0% of 10 | - | 221.1% | 91.6% |
| users without an event | 15 | 0.0% | 0.0% | 0.0% of 15 | - | 1493.9% | 1733.7% |
| full join | 15 | 0.0% | 100.0% | 0.0% of 10 | - | 67.6% | 44.1% |
| groups of groups | 15 | 60.0% | 100.0% | 50.0% of 10 | - | 34.5% | 21.1% |
| inner limit | 15 | 80.0% | 100.0% | 100.0% of 10 | - | 2.8% | 14.4% |
| month groups | 15 | 66.7% | 100.0% | 100.0% of 5 | 100.0% of 15 | 9.9% | 0.1% |
| skewed distinct | 15 | 100.0% | 100.0% | 100.0% of 10 | 100.0% of 3 | 34.4% | 19.0% |
| join on an expression | 15 | 100.0% | 100.0% | 100.0% of 10 | 100.0% of 10 | 1.6% | 0.4% |
| all | 425 | 57.9% | 95.9% | 58.5% of 253 | 100.0% of 155 | 28.9% | 5.4% |

## Does choosing the samples adaptively help?

The same two splits, fixed ladder against `--adaptive` (add `--adaptive` to the commands above). "Read" is the share of
the sampled table that all steps together read.

| Queries | Cases | Read fixed | Read adaptive | In range fixed | adaptive | Said "high" fixed | adaptive | Median error fixed | adaptive |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| scans, filters, joins, LIMIT, HAVING | 405 | 14.0% | 1.4% | 99.4% | 99.1% | 71.1% | 71.1% | 0.5% | 1.9% |
| `GROUP BY` and `DISTINCT` with many keys | 279 | 14.0% | 25.4% | 99.3% | 100.0% | 45.9% | 100.0% | 5.3% | 1.4% |
| rare matches | 201 | 14.0% | 15.8% | 100.0% | 99.5% | 7.0% | 20.4% | 42.9% | 40.2% |
| everything else | 261 | 14.0% | 13.8% | 100.0% | 100.0% | 27.6% | 27.6% | 26.4% | 28.8% |
| all | 1146 | 14.0% | 12.6% | 99.6% | 99.6% | 43.8% | 59.3% | 2.7% | 3.7% |

So it is not a free win: plain queries read ten times less and get a slightly larger error, groups read more and get a
better answer. The step rules were tuned on `dev`. The first run on these splits showed that query forms with unknown
growth went on to 64% without getting much better; they now stop at 10%, and this table is from after that change. (The
fixed-ladder column is higher than in the tables above because of the two fixes described there.)

## What is still weak

- **Rare events stay uncertain.** The range is now honest, but the predicted value itself can be far off when a
  sample holds 0 to 20 matches. A larger fraction is the only cure.
- **`UNION ALL`, `EXISTS`, `FULL JOIN` and nested groups** are covered by a wide range (about x12 to x17), not by a
  good value.
- **Output that shrinks with more data** (`NOT EXISTS` on the sampled table) was missed in all 15 cases of the first
  `fresh` run. It was fixed afterwards: the range now runs from 0 to the largest rung. The table above shows the run
  before that fix.
- **Joins** keep a range of at least x0.7 to x1.5, wider than their measured error, because one hot key can fall
  outside a sample.
- Synthetic data only, on DuckDB with row (bernoulli) sampling. Block samples on BigQuery and Snowflake keep the
  older fitted curve; nothing here says how good that is.
- Runtime and money are not measured here.
