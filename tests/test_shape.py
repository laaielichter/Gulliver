"""The claims shape.py makes about a query, checked on real rows.

`linear` means: split the sampled table into parts, and the parts' outputs add up to the full output, exactly.
`keys` means: no part has more rows than the full query, and together they have at least as many.
"""

from __future__ import annotations

import duckdb
import pytest

from gulliver.sampling import sample_query
from gulliver.shape import output_shape
from gulliver.sqlsafety import classify

LINEAR = [
    "select * from events",
    "select id from events where v > 3 order by id",
    "select e.id, u.c from events e join users u on e.u = u.id",
    "select e.id, u.c from users u join events e on e.u = u.id where u.c = 1",
    "select e.id from events e, users u where e.u = u.id",
    "select e.id, u.c from events e left join users u on e.u = u.id and u.c = 1",
    "select e.id, u.c from users u right join events e on e.u = u.id and u.c = 1",
    "select e.id from events e semi join users u on e.u = u.id",
    "select e.id from events e anti join users u on e.u = u.id",
    "select id from events where u in (select id from users where c = 2)",
    "select id from events e where not exists (select 1 from users u where u.id = e.u)",
    "select a.id, b.id from events a join events b on a.u = b.u",
    "select id from events where v > (select avg(v) from events)",
    "with c as (select id, u from events where v > 2) select c.id from c join users on c.u = users.id",
    "with c as (select id, u from events) select a.id from c a join c b on a.u = b.u",
    "select id from (select id, v from events where v < 8) t where v > 1",
    "select id, sum(v) over (partition by u) as s from events",
    "select e.id, n.x from events e cross join (values (1), (2)) n(x)",
    "select e.id, (select count(*) from users) as n from events e",
    "select id, unnest([1, 2, 3]) from events",
]
KEYS = [
    "select u, count(*) from events group by u",
    "select u, v, sum(id) from events where v > 1 group by 1, 2",
    "select distinct u from events",
    "select distinct u.c, e.v from events e join users u on e.u = u.id",
    "with g as (select u, count(*) as n from events group by u) select * from g",
    "select u.c, count(*) from events e join users u on e.u = u.id group by u.c",
]
NOT_CLAIMED = {   # a wrong claim here would give a confident wrong prediction
    "select u, count(*) from events group by u having count(*) > 12": "threshold",
    "select id from events qualify row_number() over (partition by u order by id) = 1": "threshold",
    "select * from (select *, row_number() over (partition by u order by id) rn from events) where rn = 1": "threshold",
    "with r as (select *, row_number() over (partition by u order by id) rn from events) select * from r where rn = 1":
        "threshold",
    "select u from (select u, count(*) n from events group by u) where n > 12": "unknown",
    "select u.id, e.id from users u left join events e on e.u = u.id": "unknown",
    "select u.id from users u anti join events e on e.u = u.id": "unknown",
    "select id from users where id in (select u from events)": "unknown",
    "select e.id from events e full join users u on e.u = u.id": "unknown",
    "select id from events where v = 1 union all select id from users": "unknown",
    "select id from events where v = 1 union select id from users": "unknown",
    "select * from (select id from events limit 10)": "unknown",
    "select distinct u, sum(v) over (partition by u) from events": "unknown",
    "select distinct count(*) from events group by u": "unknown",
    "select id from events offset 5": "unknown",
    "with recursive r as (select id from events union all select id + 1 from r where id < 5) select * from r": "unknown",
}


@pytest.fixture(scope="module")
def con():
    con = duckdb.connect()
    con.execute("""create table events as select i as id, case when i % 17 = 0 then null else i * 7 % 90 end as u,
                   i % 10 as v from range(1000) t(i)""")
    con.execute("create table users as select i as id, i % 5 as c from range(80) t(i)")
    con.execute("insert into users select 3, 1")   # a duplicate key, so a join fans out
    yield con
    con.close()


def _shape(sql, only=("events",)):
    return output_shape(classify(sql, "duckdb").select, "duckdb", set(only) if only else None)


def _parts(con, sql):
    count = "select count(*) from ({})"
    full = con.execute(count.format(sql)).fetchone()[0]
    parts = []
    for part in range(3):
        sampled, _ = sample_query(classify(sql, "duckdb").select, "duckdb",
                                  lambda ref, occ, p=part: f"WHERE id % 3 = {p}", {"events"}, first_only=True)
        parts.append(con.execute(count.format(sampled)).fetchone()[0])
    return full, parts


@pytest.mark.parametrize("sql", LINEAR)
def test_linear_queries_add_up_over_a_split_of_the_sampled_table(con, sql):
    assert _shape(sql).kind == "linear"
    full, parts = _parts(con, sql)
    assert sum(parts) == full > 0


@pytest.mark.parametrize("sql", KEYS)
def test_key_queries_never_show_more_groups_in_a_part(con, sql):
    assert _shape(sql).kind == "keys"
    full, parts = _parts(con, sql)
    assert max(parts) <= full <= sum(parts)


@pytest.mark.parametrize(("sql", "kind"), NOT_CLAIMED.items())
def test_nothing_is_claimed_when_the_sample_does_not_tell(sql, kind):
    assert _shape(sql).kind == kind


def test_an_aggregate_without_group_by_is_one_row():
    assert _shape("select count(*), max(v) from events").kind == "single"
    assert _shape("select count(*) from (select u from events group by u having count(*) > 3)").kind == "single"
    assert _shape("select count(*) from events having count(*) > 5").kind == "threshold"


def test_outer_limit_is_read_only_when_it_is_a_plain_number():
    assert _shape("select id from events limit 7").limit == 7
    assert _shape("select id from events").limit is None
    assert _shape("select id from events limit 10 percent").limit is None


def test_sampling_every_table_claims_only_one_table_queries():
    both = "select e.id from events e join users u on e.u = u.id"
    assert output_shape(classify(both, "duckdb").select, "duckdb", None, first_only=False).kind == "unknown"
    one = "select id from events where v = 1"
    assert output_shape(classify(one, "duckdb").select, "duckdb", None, first_only=False).kind == "linear"


def test_a_cte_name_used_twice_is_not_guessed():
    sql = ("with c as (select id, v from events) select * from (with c as (select id, v from users_x) "
           "select * from c) t")
    assert _shape(sql).kind == "unknown"


@pytest.mark.parametrize(("sql", "kind"), [
    ("select id from events prewhere v = 1 where u > 2", "linear"),
    ("select id, t from events array join tags as t", "linear"),
    ("select e.id from events e any left join users u on e.u = u.id", "linear"),
    ("select e.id from events e any join users u on e.u = u.id", "unknown"),
    ("select u.id from users u asof join events e on e.u = u.id and e.v > u.c", "unknown"),
    ("select id, u from events order by v limit 1 by u", "threshold"),
    ("select u, uniq(id) from events group by u", "keys"),
])
def test_clickhouse_forms(sql, kind):
    assert output_shape(classify(sql, "clickhouse").select, "clickhouse", {"events"}).kind == kind
