"""How the number of output rows of a query depends on the size of the sample, read from the SQL.

The rehearsal samples one occurrence of one table and reads everything else in full. For many queries the
relation between "rows sampled" and "rows returned" then follows from the query itself, and a prediction can
rest on that instead of on a curve through three points:

  linear     every sampled row adds its own output rows, independent of the others (scans, filters, key joins,
             fan-out joins against a full table). rows / fraction is unbiased.
  keys       one row per distinct key (GROUP BY, DISTINCT). Grows ever more slowly: a sample never shows more
             keys than exist, and each extra row is less likely to bring a new one.
  single     an aggregate without GROUP BY: always one row.
  fixed      the sampled table does not reach the output.
  threshold  a condition on groups or windows (HAVING, QUALIFY, `row_number() = 1` in an outer WHERE). Groups are
             smaller in a sample, so whether one passes says nothing about the full data.
  unknown    anything else. Never guessed: the caller falls back to the fitted curve with its wider range.
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlglot import exp

from .lint import _has_aggregation
from .sampling import sampling_tree
from .sqlsafety import base_tables, table_ref

LINEAR, KEYS, SINGLE, FIXED = "linear", "keys", "single", "fixed"
THRESHOLD, UNKNOWN = "threshold", "unknown"


@dataclass(frozen=True)
class Shape:
    kind: str
    limit: int | None = None   # the outer LIMIT: no run returns more rows than this
    joins: bool = False        # a sampled row can meet several rows of another source


def output_shape(tree: exp.Expression, dialect: str, only: set[str] | None, first_only: bool = True) -> Shape:
    """The shape of a query's output when the tables in `only` are sampled the way sampling.sample_query does."""
    work = sampling_tree(tree, dialect, only)
    sampled = [t for t in base_tables(work, dialect) if only is None or table_ref(t, dialect).lower() in only]
    if first_only:
        seen: set[str] = set()
        first = []
        for table in sampled:
            ref = table_ref(table, dialect).lower()
            if ref not in seen:
                seen.add(ref)
                first.append(table)
        sampled = first
    while isinstance(work, exp.Subquery) and not work.args.get("limit"):
        work = work.this
    limit = _limit(work)
    if len(sampled) != 1 or not isinstance(work, exp.Select):
        return Shape(UNKNOWN, limit)
    names: dict[str, exp.CTE | None] = {}
    for cte in work.find_all(exp.CTE):
        name = cte.alias_or_name.lower()
        names[name] = None if name in names else cte   # the same name twice: scoping decides, so do not guess
    if any(w.args.get("recursive") for w in work.find_all(exp.With)):
        return Shape(UNKNOWN, limit)
    walker = _Walker(sampled[0], names)
    kind = walker.select(work, outer=True)
    return Shape(kind, limit, walker.joins)


def _limit(node: exp.Expression) -> int | None:
    clause = node.args.get("limit")
    if isinstance(clause, exp.Fetch):
        options = clause.args.get("limit_options")
        if options is not None and (options.args.get("percent") or options.args.get("with_ties")):
            return None
        value = clause.args.get("count")
    elif isinstance(clause, exp.Limit):
        if clause.args.get("limit_options") or clause.args.get("expressions"):   # LIMIT 10 PERCENT, LIMIT n BY x
            return None
        value = clause.expression
    else:
        return None
    return int(value.this) if isinstance(value, exp.Literal) and value.is_int else None


class _Walker:
    def __init__(self, target: exp.Table, ctes: dict[str, exp.CTE | None]):
        self.target = target
        self.ctes = ctes
        self.joins = False

    def _reads(self, node: exp.Expression, seen: frozenset[str] = frozenset()) -> bool:
        """The sampled occurrence is inside this node, directly or through a CTE."""
        for table in node.find_all(exp.Table):
            if table is self.target:
                return True
            name = table.name.lower()
            cte = None if table.args.get("db") else self.ctes.get(name)
            if cte is not None and name not in seen and self._reads(cte.this, seen | {name}):
                return True
        return False

    def source(self, node: exp.Expression) -> str:
        """The shape of one item of FROM / JOIN."""
        if node.args.get("pivots") or node.args.get("sample"):
            return UNKNOWN if self._reads(node) else FIXED
        if node is self.target:
            return UNKNOWN if node.args.get("joins") else LINEAR
        if isinstance(node, exp.Table):
            if not self._reads(node):
                return FIXED
            cte = self.ctes.get(node.name.lower())
            inner = cte.this if cte is not None else None
            return self.select(inner) if isinstance(inner, exp.Select) else UNKNOWN
        if not self._reads(node):
            return FIXED
        if isinstance(node, exp.Subquery) and isinstance(node.this, exp.Select) and not node.args.get("limit") \
                and not node.args.get("joins"):
            return self.select(node.this)
        return UNKNOWN

    def select(self, node: exp.Select, outer: bool = False) -> str:
        args = node.args
        from_ = args.get("from_") or args.get("from")
        if from_ is None or args.get("laterals") and any(self._reads(x) for x in args["laterals"]):
            return UNKNOWN
        if any(args.get(k) for k in ("match", "connect", "sample", "distribute", "cluster", "pivots")):
            return UNKNOWN
        aggregates, group, distinct = _has_aggregation(node), args.get("group"), args.get("distinct")
        if aggregates and not group and not args.get("having") and not args.get("qualify"):
            if args.get("offset") or _set_returning(node):
                return UNKNOWN
            return SINGLE
        if not outer and (args.get("limit") or args.get("offset")):
            return UNKNOWN
        if isinstance(args.get("limit"), exp.Limit) and args["limit"].args.get("expressions"):
            return THRESHOLD      # ClickHouse LIMIT n BY key: keeps rows per group
        if args.get("offset"):
            return UNKNOWN

        joins = args.get("joins") or []
        kinds = [self.source(from_.this)] + [self.source(j.this) for j in joins]
        moving = [i for i, kind in enumerate(kinds) if kind != FIXED]
        if len(moving) != 1:      # 0: it is only read in WHERE / SELECT / ON; 2: cannot happen with one occurrence
            return UNKNOWN
        at = moving[0]
        kind = kinds[at]
        if kind != LINEAR:
            plain = not joins and not any(args.get(k) for k in ("where", "group", "distinct", "qualify", "having"))
            return kind if plain and not _set_returning(node) else (THRESHOLD if kind == THRESHOLD else UNKNOWN)
        for index, join in enumerate(joins, start=1):
            side, how = (join.args.get("side") or "").upper(), (join.args.get("kind") or "").upper()
            method = (join.args.get("method") or "").upper()
            if method not in ("", "NATURAL", "HASH", "LOOP", "MERGE") or side == "FULL":
                return UNKNOWN
            if how in ("ANY", "ASOF") and (index == at or side != "LEFT"):
                return UNKNOWN    # ClickHouse: at most one partner per key, so rows are not independent
            if index == at and (side == "LEFT" or how in ("SEMI", "ANTI")):
                return UNKNOWN    # rows of the other side stay whether or not they meet a sampled row
            if index > at and side == "RIGHT":
                return UNKNOWN
            if index >= at and how not in ("SEMI", "ANTI"):
                self.joins = True
        if args.get("laterals") or _set_returning(node):
            self.joins = True
        if args.get("having") or args.get("qualify"):
            return THRESHOLD
        windows = any(p.find(exp.Window) for p in node.expressions)
        if group or distinct:
            if (group and (distinct or _set_returning(node))) or windows:
                return UNKNOWN
            return KEYS
        if windows and not outer:
            return THRESHOLD if _filters_above(node) else UNKNOWN
        return LINEAR


def _set_returning(node: exp.Select) -> bool:
    return any(p.find(exp.Unnest, exp.Explode, exp.Posexplode, exp.GenerateSeries) for p in node.expressions)


def _filters_above(node: exp.Select) -> bool:
    above = node.find_ancestor(exp.Select)
    return above is None or bool(above.args.get("where"))   # a CTE has no direct parent query: be careful
