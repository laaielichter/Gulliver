"""The Gulliver workflow: status -> inspect -> preflight -> rehearse -> run -> receipt.

Every public function returns a plain JSON-ready dict with at least
  status     ok | warn | block | needs_rehearsal | needs_approval | skipped | error
  next_step  one sentence telling the agent what to do next
The CLI and the MCP server are thin wrappers around these functions.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from . import __version__, adaptive, cancel, guard, identity, reservations
from .config import ConfigError, Connection, Settings
from .engines import Engine, EngineError, TableInfo, dialect_for, get_engine
from .extrapolate import BANDS, Fit, fit_output_rows, fit_power_law, overall_confidence
from .lint import Finding, _has_aggregation, _outer_select, lint, summarize
from .relations import add_joins, suggest
from .sampling import sample_query, sampling_tree
from .security import policy_for
from .shape import output_shape
from .sqlsafety import SYNTAX_ERROR_NEXT_STEP, Statement, base_tables, classify, table_ref
from .store import Store

DEFAULT_FRACTIONS = (0.01, 0.03, 0.1)
SMALL_DATA_ROWS = 10_000
SYSTEM_SAMPLING_ROWS = 1_000_000
FEW_SAMPLED_ROWS = 2_000         # smallest rung reading fewer rows than this -> wider range
REHEARSAL_RUNG_TIMEOUT_S = 300.0

WORKFLOW = ("1 gulliver_inspect (what is big?)  2 gulliver_preflight (cost + lint)  "
            "3 gulliver_rehearse when asked (1% -> 10%, predicts 100%)  4 gulliver_run (gated)  "
            "5 gulliver_receipt (proof for the human)")


# -- helpers ---------------------------------------------------------------------------
@contextmanager
def _engine(settings: Settings, connection: str | None, read_only: bool = True) -> Iterator[tuple[Connection, Engine]]:
    conn = settings.connection(connection)
    token = cancel.current()   # set by the MCP server for calls a client can cancel
    if token is not None and token.cancelled:
        raise EngineError(cancel.MESSAGE)
    engine = get_engine(conn, read_only=read_only)
    if token is not None:
        token.attach(engine)
    try:
        yield conn, engine
    except KeyboardInterrupt:      # Ctrl-C in the CLI: the database does not notice by itself
        try:
            engine.interrupt()
        except Exception:
            pass
        raise
    finally:
        if token is not None:
            token.detach(engine)
        engine.close()


def _error(message: str, next_step: str = "Fix the problem above and try again.", **extra: Any) -> dict[str, Any]:
    return {"status": "error", "error": message, "next_step": next_step, **extra}


class UsageError(ValueError):
    """A malformed flag value: the message names the option, ``next_step`` carries a working example."""

    def __init__(self, message: str, next_step: str):
        super().__init__(message)
        self.next_step = next_step


def _fmt_usd(value: float | None) -> str:
    if value is None:
        return "unknown"
    if value == 0:
        return "$0"
    return f"${value:,.4f}" if value < 1 else f"${value:,.2f}"


def _fmt_bytes(value: int | float | None) -> str:
    if value is None:
        return "unknown"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB", "PB"):
        if size < 1024 or unit == "PB":
            return f"{size:,.0f} {unit}" if unit == "B" else f"{size:,.1f} {unit}"
        size /= 1024
    return f"{size} B"  # pragma: no cover


def _table_infos(engine: Engine, statement: Statement) -> tuple[dict[str, TableInfo], list[str]]:
    infos: dict[str, TableInfo] = {}
    notes: list[str] = []
    for ref in statement.tables:
        try:
            info = engine.table_info(ref)
        except EngineError as exc:
            notes.append(f"{ref}: {exc}")
            continue
        if info is not None:
            infos[ref.lower()] = info
        else:
            notes.append(f"{ref}: no metadata found")
    return infos, notes


def _store(settings: Settings) -> Store:
    return Store(settings.state_dir, settings)


def _runaway():
    from . import runaway  # imported late: runaway uses helpers from this module

    return runaway


# -- status ----------------------------------------------------------------------------
def status(settings: Settings, connection: str | None = None) -> dict[str, Any]:
    active_connection = settings.connection(connection)  # raises ConfigError for an unknown -c name
    spent = _store(settings).spent_today()
    budget = settings.budget
    held = reservations.open_holds(settings)
    res = {
        "status": "ok",
        "version": __version__,
        "connections": [c.public_dict() for c in settings.connections.values()],
        "default_connection": settings.default_connection,
        "budget": budget.as_dict(),
        "spent_today": spent,
        "reserved_now": held,
        "remaining_today_usd": round(max(0.0, budget.day_usd - spent["usd"] - (held["usd"] or 0.0)), 6),
        "caller": _runaway().caller_status(settings),
        "workflow": WORKFLOW,
        "next_step": "Call gulliver_inspect to see which tables are big, then gulliver_preflight your SQL.",
    }
    if settings.checks:
        res["checks"] = list(settings.checks.keys())
    if active_connection.engine in ("mysql", "mariadb"):
        res["next_step"] = "Inspect MySQL/MariaDB metadata; query execution and estimates are unavailable."
    if _nothing_configured(settings):
        res["next_step"] = NOT_CONFIGURED
    return res


NOT_CONFIGURED = ("No database is configured, so this is an empty in-memory DuckDB. Ask the human to run `gulliver "
                  "discover --write` in the project (it finds databases and writes gulliver.toml), or to start the "
                  "server with --dsn.")


def _nothing_configured(settings: Settings) -> bool:
    conns = list(settings.connections.values())
    return len(conns) == 1 and conns[0].name == "default" and conns[0].params == {"path": ":memory:"}


# -- inspect ---------------------------------------------------------------------------
def inspect(settings: Settings, connection: str | None = None, table: str | None = None,
            limit: int = 25) -> dict[str, Any]:
    if not table and not 1 <= limit <= 200:
        return _error("--limit must be between 1 and 200.", "Use a limit from 1 to 200, for example --limit 25.")
    try:
        with _engine(settings, connection) as (conn, engine):
            metadata_only = engine.name == "mysql"
            if table:
                info = engine.table_info(table)
                if info is None:
                    return _error(f"Table not found or no metadata: {table}",
                                  "Call gulliver_inspect without a table to list what exists.",
                                  connection=conn.name)
                table_dict = info.as_dict(with_columns=True)
                guard.tag_columns(settings, conn, table_dict)
                add_joins(engine, info, table_dict)
                return {"status": "ok", "connection": conn.name, "engine": conn.engine,
                        "table": table_dict,
                        "next_step": ("Metadata only; query execution and estimates are not available yet." if metadata_only else
                                      "Write your SQL using only the columns you need, then call gulliver_preflight.")}
            tables = engine.list_tables(limit=limit)
            return {"status": "ok", "connection": conn.name, "engine": conn.engine,
                    "tables": [t.as_dict() for t in tables],
                    "next_step": NOT_CONFIGURED if not tables and _nothing_configured(settings) else
                    ("Inspect one table for its columns; query execution is not available yet." if metadata_only else
                     "Inspect one table for its columns, or call gulliver_preflight with your SQL.")}
    except (EngineError, ConfigError) as exc:
        return _error(str(exc))


# -- lint ------------------------------------------------------------------------------
def lint_sql(sql: str, dialect: str = "duckdb") -> dict[str, Any]:
    statement = classify(sql, dialect)
    if statement.kind == "block" or statement.select is None:
        return {"status": "block", "statement": statement.public(), "lint": [],
                "next_step": SYNTAX_ERROR_NEXT_STEP if statement.parse_error else
                "Send a single SELECT (or CREATE/INSERT ... SELECT)."}
    findings = lint(statement.select, dialect)
    counts = summarize(findings)
    state = "block" if counts["error"] else ("warn" if counts["warn"] else "ok")
    result = {"status": state, "statement": statement.public(), "lint": [f.as_dict() for f in findings],
              "counts": counts,
              "next_step": ("Fix the errors listed in lint." if counts["error"] else
                            "Call gulliver_preflight against a connection for cost and size.")}
    _attach_autofix(result, sql, dialect, None)
    return result


def _attach_autofix(result: dict[str, Any], sql: str, dialect: str, table_info: dict[str, dict] | None) -> None:
    """When a result-preserving rewrite exists, hand the agent the fixed SQL right away (no extra call)."""
    from .verify import quick_rewrite

    try:
        out = quick_rewrite(sql, dialect, table_info)  # the rewrite, plus a short test on generated data
    except Exception:  # an autofix hint must never break preflight or lint
        return
    if not out.get("changes"):
        return
    result["autofix"] = {"fixed_sql": out["fixed_sql"], "same_result": True,
                         "rules": sorted({c["rule"] for c in out["changes"]}),
                         "changes": out["changes"]}
    if out.get("verify"):
        result["autofix"]["verified"] = out["verify"]
    result["next_step"] = (result.get("next_step", "") + " autofix.fixed_sql returns exactly the same rows and avoids "
                           "the " + ", ".join(result["autofix"]["rules"]) + " problem; prefer it.").strip()


# -- preflight -------------------------------------------------------------------------
def _gate(settings: Settings, engine: Engine, estimate: Any, findings: list[Finding],
          spent_usd: float) -> dict[str, Any]:
    budget = settings.budget
    blocks: list[str] = []
    warnings: list[str] = []
    cost = estimate.cost_usd if estimate is not None else None
    bytes_ = estimate.bytes if estimate is not None else None

    errors = [f for f in findings if f.severity == "error"]
    if errors:
        blocks.append("scale lint errors: " + ", ".join(f"{f.rule} {f.name}" for f in errors))
    if cost is not None and cost > budget.max_query_usd:
        blocks.append(f"estimated cost {_fmt_usd(cost)} is over the per-query limit {_fmt_usd(budget.max_query_usd)}")
    if bytes_ is not None and bytes_ > budget.max_bytes:
        blocks.append(f"estimated scan {_fmt_bytes(bytes_)} is over the limit {_fmt_bytes(budget.max_bytes)}")
    if cost is not None and spent_usd + cost > budget.day_usd:
        blocks.append(f"today's budget: spent {_fmt_usd(spent_usd)} + {_fmt_usd(cost)} > {_fmt_usd(budget.day_usd)}")
    for f in findings:
        if f.severity == "warn":
            warnings.append(f"{f.rule} {f.name}")

    needs_rehearsal = False
    if cost is not None and engine.billed and cost > budget.rehearse_over_usd:
        needs_rehearsal = True
    if bytes_ is not None and bytes_ > budget.rehearse_over_bytes and (cost is None or not engine.billed):
        needs_rehearsal = True
    if engine.billed and cost is None and bytes_ is None:
        needs_rehearsal = True

    status = "block" if blocks else ("warn" if warnings else "ok")
    return {
        "status": status,
        "blocks": blocks,
        "warnings": warnings,
        "needs_rehearsal": needs_rehearsal,
        "needs_approval": bool(cost is not None and cost > budget.approval_over_usd),
    }


def _preflight_core(settings: Settings, sql: str, connection: str | None) -> dict[str, Any]:
    conn = settings.connection(connection)
    dialect = dialect_for(conn.engine)
    statement = classify(sql, dialect, policy_for(conn))
    base: dict[str, Any] = {
        "action": "preflight",
        "connection": conn.name,
        "engine": conn.engine,
        "sql": sql.strip(),
        "sql_hash": statement.sql_hash,
        "statement": statement.public(),
    }
    if statement.kind == "block":
        base.update(status="block", gate={"status": "block", "blocks": [statement.reason]},
                    next_step=SYNTAX_ERROR_NEXT_STEP if statement.parse_error else statement.reason if statement.code else
                    "Rewrite it as one SELECT (or CREATE/INSERT ... SELECT). " + statement.reason)
        return base

    store = _store(settings)
    with _engine(settings, connection) as (_, engine):
        infos, table_notes = _table_infos(engine, statement)
        findings = lint(statement.select, dialect, {k: v.as_dict() for k, v in infos.items()})
        findings, shield = guard.check_query(settings, conn, statement, dialect, infos, findings)
        select_sql = statement.select.sql(dialect=dialect)
        try:
            estimate = engine.estimate(select_sql)
        except EngineError as exc:
            hints = suggest(engine, statement.select, statement.tables, infos, str(exc))
            base.update(status="error", error=str(exc), lint=[f.as_dict() for f in findings],
                        tables=[t.as_dict() for t in infos.values()], **hints,
                        next_step="The engine rejected the SQL. " + (
                            "Use a name from did_you_mean, then preflight again." if hints.get("did_you_mean") else
                            "Fix it (check table and column names with gulliver_inspect) and preflight again."))
            return base
        spent = store.spent_today()["usd"]
        gate = _gate(settings, engine, estimate, findings, spent)
        if shield["blocks"]:
            gate.update(status="block", blocks=gate["blocks"] + shield["blocks"])

    if gate["status"] == "block":
        next_step = "Do not run this. Fix: " + "; ".join(gate["blocks"]) + "."
    elif gate["needs_rehearsal"]:
        next_step = "Call gulliver_rehearse with the same SQL before gulliver_run (the scan is big)."
    elif gate["needs_approval"]:
        next_step = "Call gulliver_run; it will ask a human to approve because of the cost."
    else:
        next_step = "Within budget. You may call gulliver_run with the same SQL."
    base.update(
        status=gate["status"],
        tables=[t.as_dict() for t in infos.values()],
        estimate=estimate.as_dict(),
        lint=[f.as_dict() for f in findings],
        gate=gate,
        next_step=next_step,
    )
    if table_notes:
        base["notes"] = table_notes
    if shield["sensitive_columns"]:
        base["sensitive_columns"] = shield["sensitive_columns"]
    if findings:
        _attach_autofix(base, sql, dialect, {k: v.as_dict(with_columns=True) for k, v in infos.items()})
    return base


def preflight(settings: Settings, sql: str, connection: str | None = None) -> dict[str, Any]:
    try:
        result = _preflight_core(settings, sql, connection)
    except (EngineError, ConfigError) as exc:
        return _error(str(exc))
    _store(settings).save_receipt(result)
    return result


# -- rehearse --------------------------------------------------------------------------
def _choose_sample_tables(infos: dict[str, TableInfo], statement: Statement, mode: str) -> tuple[set[str] | None, int | None]:
    sized = [(ref, info) for ref, info in infos.items() if (info.rows or info.bytes)]
    largest_rows = max((info.rows or 0 for _, info in sized), default=None)
    if mode == "all" or not sized:
        return None, largest_rows
    ref, _ = max(sized, key=lambda item: ((item[1].rows or 0), (item[1].bytes or 0)))
    return {ref}, largest_rows


def _occurrence_seed(seed: int, occurrence: int) -> int:
    """Each occurrence of a table gets its own seed. With one seed, two occurrences of a table hold the same
    rows, every row meets itself in a self-join, and the small rungs come out too big (the fit then
    underestimates the full run)."""
    return seed + 7919 * occurrence


def _lower_confidence(fit: Fit, to: str | None = None) -> None:
    """Lower a fit's confidence one level (or to `to`) and widen its range to match."""
    order = ["low", "medium", "high"]
    if fit.value is None or fit.confidence not in order:
        return
    target = to or order[max(0, order.index(fit.confidence) - 1)]
    if order.index(target) >= order.index(fit.confidence):
        return
    fit.confidence = target
    lo, hi = BANDS[target]
    if fit.method == "counting":     # its range is a real counting error: only ever widen it
        fit.low, fit.high = min(fit.low or 0.0, fit.value * lo), max(fit.high or 0.0, fit.value * hi)
    else:
        fit.low, fit.high = fit.value * lo, fit.value * hi


def _repeated_tables(statement: Statement, dialect: str, only: set[str] | None) -> dict[str, int]:
    """Sampled tables that the query reads more than once (self-joins, IN/EXISTS on the same table,
    a CTE used twice), with how often."""
    counts: dict[str, int] = {}
    for table in base_tables(sampling_tree(statement.select, dialect, only), dialect):
        ref = table_ref(table, dialect)
        if only is None or ref.lower() in only:
            counts[ref] = counts.get(ref, 0) + 1
    return {ref: n for ref, n in counts.items() if n > 1}


def rehearse(settings: Settings, sql: str, connection: str | None = None,
             fractions: list[float] | None = None, sample: str = "largest", method: str = "auto",
             seed: int = 42, progress: Callable[[int, int, str], None] | None = None,
             adapt: bool = False, max_fraction: float = adaptive.MAX_FRACTION) -> dict[str, Any]:
    """`progress(done, total, message)` is called after each rung (the MCP server turns it into notifications).

    adapt=True: start at 1% and let each result decide the next step, up to `max_fraction` (see adaptive.py)."""
    if adapt and fractions:
        return _error("adaptive and fractions exclude each other.",
                      "Leave --fractions out to let Gulliver choose the steps, or leave --adaptive out.")
    if isinstance(max_fraction, bool) or not 0.01 <= max_fraction < 1:
        return _error(f"--max-fraction must be at least 0.01 and below 1, got {max_fraction}.",
                      "For example --adaptive --max-fraction 0.3.")
    try:
        return _rehearse(settings, sql, connection, fractions, sample, method, seed, progress,
                         max_fraction if adapt else None)
    except ConfigError as exc:
        return _error(str(exc))
    except EngineError as exc:
        return _error(_scrubbed(settings, connection, sql, exc))


def _rehearse(settings: Settings, sql: str, connection: str | None, fractions: list[float] | None,
              sample: str, method: str, seed: int,
              progress: Callable[[int, int, str], None] | None = None,
              max_fraction: float | None = None) -> dict[str, Any]:
    budget = settings.budget
    store = _store(settings)
    conn = settings.connection(connection)
    dialect = dialect_for(conn.engine)
    statement = classify(sql, dialect, policy_for(conn))
    result: dict[str, Any] = {
        "action": "rehearse", "connection": conn.name, "engine": conn.engine, "sql": sql.strip(),
        "sql_hash": statement.sql_hash, "statement": statement.public(),
    }
    if statement.kind == "block":
        result.update(status="block", next_step=SYNTAX_ERROR_NEXT_STEP if statement.parse_error else statement.reason)
        return result
    if sample not in ("largest", "all"):
        return _error("sample must be 'largest' or 'all'")
    try:
        fracs = sorted({float(f) for f in (fractions or DEFAULT_FRACTIONS)})
    except (ValueError, TypeError):
        return _error("fractions must be between 0 and 1, e.g. [0.01, 0.03, 0.1]")
    if not fracs or any(not (0 < f < 1) for f in fracs):
        return _error("fractions must be between 0 and 1, e.g. [0.01, 0.03, 0.1]")
    if seed < 0:
        return _error("--seed must be 0 or more")

    with _engine(settings, connection) as (_, engine):
        infos, table_notes = _table_infos(engine, statement)
        findings = lint(statement.select, dialect, {k: v.as_dict() for k, v in infos.items()})
        findings, shield = guard.check_query(settings, conn, statement, dialect, infos, findings)
        if shield["blocks"]:
            result.update(status="block", lint=[f.as_dict() for f in findings], reasons=shield["blocks"],
                          next_step="Do not rehearse this. Fix: " + "; ".join(shield["blocks"]) + ".")
            return result
        select_sql = statement.select.sql(dialect=dialect)
        full_estimate = engine.estimate(select_sql)
        only, largest_rows = _choose_sample_tables(infos, statement, sample)

        if largest_rows is not None and largest_rows < SMALL_DATA_ROWS:
            result.update(status="skipped", reason=f"The data is small (largest table {largest_rows:,} rows). "
                                                    "A rehearsal adds nothing here.",
                          estimate=full_estimate.as_dict(),
                          next_step="Call gulliver_run directly (it is still budget-checked).")
            return result

        methods = engine.supported_methods()
        repeated = _repeated_tables(statement, dialect, only)
        if method == "auto":
            # Block (system) samples are cheap but lumpy, and two lumpy samples of one table make a join
            # very noisy. A table read more than once is read in full anyway (or sampled twice), so take
            # the row-level sample there.
            # On local DuckDB a row-level sample costs only a local scan, and DuckDB's vector-sized system
            # samples were measured to miss the range on plain scans and key joins, so take bernoulli there.
            big = (largest_rows or 0) >= SYSTEM_SAMPLING_ROWS and engine.name != "duckdb"
            chosen = "system" if ("bernoulli" not in methods or (big and not repeated)) else "bernoulli"
        elif method in methods:
            chosen = method
        else:
            return _error(f"method '{method}' is not supported by {engine.name}; use one of {', '.join(methods)}")

        result["receipt_id"] = store.new_id("rehearse")
        loop_guard = _runaway().check(settings, engine, sql, connection=conn.name, sql_hash=statement.sql_hash,
                                 kind="rehearsal", cost=None, bytes_=None, receipt_id=result["receipt_id"],
                                 repeats=False)
        if loop_guard["status"] != "ok":
            result.update(status=loop_guard["status"], next_step=loop_guard["next_step"], **loop_guard["extra"])
            store.save_receipt(result)
            return result
        baseline = engine.baseline_latency()
        rungs: list[dict[str, Any]] = []
        stopped: str | None = None
        shape = output_shape(statement.select, dialect, only, first_only=(sample == "largest"))

        by_row = all(engine.samples_rows(t, chosen) for t in statement.tables if only is None or t.lower() in only)

        def rows_fit_of(done: list[dict[str, Any]]) -> Fit:
            return fit_output_rows([r["fraction"] for r in done], [r["output_rows"] for r in done], shape.kind,
                                   shape.limit, shape.joins, row_sample=by_row)

        choice: adaptive.Choice | None = None
        todo = list(fracs) if max_fraction is None else [adaptive.STEPS[0]]

        while todo:
            fraction = todo.pop(0)
            sampled_sql, sampled_tables = sample_query(
                statement.select, dialect,
                lambda ref, occ, f=fraction: engine.sample_clause_for(ref, f, _occurrence_seed(seed, occ), chosen),
                only, first_only=(sample == "largest"))
            rung_cost = None
            if engine.billed:
                try:
                    rung_est = engine.estimate(sampled_sql)
                    rung_cost = rung_est.cost_usd
                except EngineError as exc:
                    stopped = (f"the engine rejected the sampled query at {fraction:.0%}: "
                               f"{guard.scrub_error(settings, conn, sql, dialect, str(exc))}")
                    break
            if rung_cost is None and len(rungs) >= 2:
                fit = fit_power_law("runtime_s", [r["fraction"] for r in rungs],
                                    [r["elapsed_s"] for r in rungs], target=fraction, offset=baseline)
                predicted_rt = fit.high or fit.value
                if predicted_rt is not None and predicted_rt > min(budget.max_runtime_s, REHEARSAL_RUNG_TIMEOUT_S):
                    stopped = (f"the {fraction:.0%} rung would take about {predicted_rt:.0f}s; stopped to stay "
                               "within the time limit")
                    break
                rung_cost = engine.cost_for(None, fit.value) if engine.billed else 0.0
            if rung_cost is not None and rung_cost > budget.max_query_usd:
                stopped = f"the {fraction:.0%} rung alone would cost {_fmt_usd(rung_cost)}"
                break
            rung_timeout = min(budget.max_runtime_s, REHEARSAL_RUNG_TIMEOUT_S)
            try:
                with reservations.reserve(settings, engine, cost=rung_cost, kind="rehearsal", connection=conn.name,
                                          sql_hash=statement.sql_hash, timeout_s=rung_timeout) as hold:
                    res = engine.execute(sampled_sql, preview_rows=0, timeout_s=rung_timeout,
                                         max_bytes_billed=engine.max_bytes_for_cost(hold.cap(budget.max_query_usd)))
                    cost = (res.cost_usd if res.cost_usd is not None
                            else engine.cost_for(res.bytes_processed, res.elapsed_s))
                    hold.settle({"kind": "rehearsal", "connection": conn.name, "engine": conn.engine,
                                 "sql_hash": statement.sql_hash, "fraction": fraction,
                                 "cost_usd": cost, "bytes": res.bytes_processed, "elapsed_s": round(res.elapsed_s, 4),
                                 **loop_guard["ledger"]})
            except reservations.OverBudget as exc:
                stopped = f"the {fraction:.0%} rung does not fit in {exc}"
                break
            except EngineError as exc:
                state = cancel.outcome()
                if state is not None:
                    result.update(status="error", error=cancel.MESSAGE, reason="cancelled", database_query=state,
                                  rungs=rungs, next_step="The rehearsal was cancelled. " + cancel.MEANING[state])
                    store.save_receipt(result)
                    return result
                stopped = f"the {fraction:.0%} rung failed: {guard.scrub_error(settings, conn, sql, dialect, str(exc))}"
                break
            rungs.append({"fraction": fraction, "elapsed_s": round(res.elapsed_s, 4), "output_rows": res.rows,
                          "bytes": res.bytes_processed, "cost_usd": cost, "sampled_tables": sampled_tables})
            if progress is not None:
                progress(len(rungs), len(rungs) + len(todo) + (max_fraction is not None),
                         f"{fraction:.0%} sample: {res.rows:,} rows in {res.elapsed_s:.2f}s")

            if max_fraction is not None:
                done = [r["fraction"] for r in rungs]
                choice = adaptive.next_fraction(
                    done, [r["output_rows"] for r in rungs], rows_fit_of(rungs),
                    fit_power_law("runtime_s", done, [r["elapsed_s"] for r in rungs], offset=baseline),
                    budget.max_runtime_s, max_fraction, small_rows=budget.max_output_rows)
                if choice.fraction is not None:
                    todo = [choice.fraction]

    if not rungs:
        result.update(status="error", error=f"No rung could run: {stopped}", lint=[f.as_dict() for f in findings],
                      next_step="Fix the SQL or lower the fractions, then rehearse again.")
        return result

    fs = [r["fraction"] for r in rungs]
    fits: list[Fit] = [
        fit_power_law("runtime_s", fs, [r["elapsed_s"] for r in rungs], offset=baseline),
        rows_fit_of(rungs),
    ]
    if any(r["bytes"] for r in rungs):
        fits.append(fit_power_law("bytes", fs, [r["bytes"] for r in rungs]))
    by_name = {f.metric: f for f in fits}
    runtime_fit = by_name["runtime_s"]
    if runtime_fit.confidence != "none" and all(r["elapsed_s"] - baseline < 0.05 for r in rungs):
        runtime_fit.confidence = "low"
        runtime_fit.notes.append("Every rung finished in under 50 ms above the overhead; runtime is a rough guess.")
    elif runtime_fit.confidence == "high" and max(r["elapsed_s"] for r in rungs) < 0.5:
        runtime_fit.confidence = "medium"
        runtime_fit.notes.append("Rungs were short (under 0.5 s), so fixed costs blur the curve; "
                                 "treat the runtime as a rough range.")

    # When the output grows faster than the runtime did, the full run still has to produce (and ship) every
    # row, so runtime follows the output. Re-predict from the last rung with the output exponent (safe side).
    rows_k = by_name["output_rows"].exponent
    if (rows_k is not None and runtime_fit.exponent is not None and rows_k > 1.0
            and rows_k > runtime_fit.exponent + 0.2 and runtime_fit.value is not None):
        last = rungs[-1]
        follow = baseline + max(last["elapsed_s"] - baseline, 0.0) * (1.0 / last["fraction"]) ** rows_k
        if follow > runtime_fit.value:
            scale = follow / runtime_fit.value
            runtime_fit.value = follow
            runtime_fit.low = (runtime_fit.low or follow) * scale
            runtime_fit.high = (runtime_fit.high or follow) * scale
            runtime_fit.exponent = rows_k
            runtime_fit.notes.append("Output grows faster than the measured runtime; runtime re-predicted to follow "
                                     "the output (every row still has to be produced).")

    # A GROUP BY result cannot have more rows than there are distinct keys, so group counts flatten out
    # (saturate) as the data grows. A power law misses that; cap it with what we observed and the planner.
    rows_fit = by_name["output_rows"]
    outer = _outer_select(statement.select)
    capped = False
    if (outer is not None and _has_aggregation(outer) and rows_fit.value is not None
            and rows_fit.method == "power_law"):
        observed = max(r["output_rows"] for r in rungs)
        cap = max(observed, full_estimate.rows or 0)
        if cap and rows_fit.value > cap * 1.5:
            rows_fit.value = float(cap)
            rows_fit.low = float(observed)
            rows_fit.high = float(cap) * 2
            capped = True
            rows_fit.notes.append("Grouped result: group counts saturate, so the prediction is capped by the "
                                  "largest rung and the planner estimate.")

    if repeated:
        listed = ", ".join(f"{ref} ({n}x)" for ref, n in repeated.items())
        if sample == "largest":
            rows_fit.notes.append(f"Read more than once: {listed}. Only the first occurrence is sampled; the others "
                                  "are read in full on every rung, so the output grows ~linearly and stays unbiased.")
        else:
            # Each side is sampled independently, so a join between them grows with fraction^2: the sampling
            # noise of both sides multiplies, and the fit extrapolates 100x from the 10% rung instead of 10x.
            rows_fit.notes.append(f"Read more than once: {listed}. Every occurrence is sampled with its own seed, "
                                  "so a join between them grows with fraction^2 (exponent ~2) and the noise of both "
                                  "samples multiplies; the default --sample largest gives a tighter range.")
            for fit in (rows_fit, runtime_fit):
                if fit.method == "power_law":
                    _lower_confidence(fit, "low")

    sampled_rows = (largest_rows or 0) * rungs[0]["fraction"]
    # flat or capped (grouped) results need few rows; growing ones do not
    flat = capped or (rows_fit.exponent is not None and rows_fit.exponent < 0.3)
    if largest_rows and sampled_rows < FEW_SAMPLED_ROWS and not flat:
        # a plain count or a number of groups already carries its own error; a curve or a fan-out join does not
        noisy = rows_fit.method == "power_law" or (rows_fit.method == "counting" and shape.joins)
        if noisy:
            rows_fit.notes.append(f"The smallest rung read only about {sampled_rows:,.0f} rows of the sampled table; "
                                  "with so few rows a skewed key makes the curve noisy, so the range is wider.")
            _lower_confidence(rows_fit)
        _lower_confidence(runtime_fit)

    predictions = {f.metric: f.as_dict() for f in fits}
    # money: exact dry-run bytes beat extrapolated bytes; otherwise use the engine's cost model
    cost_pred: dict[str, Any]
    if full_estimate.cost_usd is not None and full_estimate.accuracy == "exact":
        cost_pred = {"value": full_estimate.cost_usd, "low": full_estimate.cost_usd, "high": full_estimate.cost_usd,
                     "source": "full-query dry run (exact bytes)"}
    else:
        bytes_fit = by_name.get("bytes")
        cost_pred = {
            "value": engine.cost_for(int(bytes_fit.value) if bytes_fit and bytes_fit.value else None, runtime_fit.value),
            "low": engine.cost_for(int(bytes_fit.low) if bytes_fit and bytes_fit.low else None, runtime_fit.low),
            "high": engine.cost_for(int(bytes_fit.high) if bytes_fit and bytes_fit.high else None, runtime_fit.high),
            "source": "engine cost model on predicted runtime/bytes" if engine.billed else "local engine: no money",
        }
        if full_estimate.cost_usd is not None and full_estimate.accuracy == "upper_bound":
            # the engine promises the run costs no more than this, so no prediction may go above it
            top = full_estimate.cost_usd
            cost_pred.update({k: top if cost_pred[k] is None else min(cost_pred[k], top) for k in ("value", "high")})
            cost_pred["low"] = None if cost_pred["low"] is None else min(cost_pred["low"], top)
            cost_pred["source"] += "; at most the full-query dry run (upper bound)"
    predictions["cost_usd"] = {k: (round(v, 6) if isinstance(v, float) else v) for k, v in cost_pred.items()}
    confidence = overall_confidence(fits)

    reasons: list[str] = []
    warn: list[str] = []
    if not rows_fit.reliable:
        confidence = "low"
        warn.append("the number of output rows cannot be extrapolated from a sample: " + rows_fit.notes[0])
    if runtime_fit.value is not None and runtime_fit.value > budget.max_runtime_s:
        reasons.append(f"predicted runtime {runtime_fit.value:,.0f}s is over the limit {budget.max_runtime_s:,.0f}s")
    if cost_pred["value"] is not None and cost_pred["value"] > budget.max_query_usd:
        reasons.append(f"predicted cost {_fmt_usd(cost_pred['value'])} is over the limit {_fmt_usd(budget.max_query_usd)}")
    for fit in fits:
        if fit.exponent is not None and fit.exponent > 1.3 and fit.metric in ("runtime_s", "output_rows"):
            warn.append(f"{fit.metric} grows faster than the data (exponent {fit.exponent:.2f})")
    if confidence in ("low", "none"):
        warn.append("low confidence: treat the prediction as a rough range")
    if stopped:
        warn.append("ladder stopped early: " + stopped)
    out_rows = by_name["output_rows"].value
    if out_rows and largest_rows and out_rows > 2 * largest_rows:
        warn.append(f"the query multiplies rows: about {out_rows:,.0f} output rows from at most {largest_rows:,} "
                    f"input rows per table ({out_rows / largest_rows:,.0f}x). Check the join keys: a join on a "
                    "non-unique key matches every pair.")
    if out_rows and out_rows > budget.max_output_rows:
        warn.append(f"the full result has about {out_rows:,.0f} rows; only {budget.max_output_rows} come back as a "
                    "preview. Aggregate if you need all of it.")

    state = "block" if reasons else ("warn" if warn else "ok")
    if state == "block":
        next_step = "Do not run the full query. Fix: " + "; ".join(reasons) + ". Narrow the filter or aggregate earlier."
    elif warn:
        next_step = "You may call gulliver_run, but read the warnings first (it is still gated)."
    else:
        next_step = "Prediction is within budget. Call gulliver_run with the same SQL."
    result.update(
        status=state,
        method=chosen,
        sample=sample,
        baseline_s=round(baseline, 4),
        rungs=rungs,
        prediction=predictions,
        confidence=confidence,
        estimate=full_estimate.as_dict(),
        lint=[f.as_dict() for f in findings],
        reasons=reasons,
        warnings=warn,
        next_step=next_step,
    )
    if max_fraction is not None and choice is not None:
        result["adaptive"] = {"stopped": "budget" if stopped else choice.code, "why": stopped or choice.why,
                              "steps": fs, "read_fraction": round(sum(fs), 4), "max_fraction": max_fraction}
    if table_notes:
        result["notes"] = table_notes
    store.save_receipt(result)
    return result


# -- run -------------------------------------------------------------------------------
def run(settings: Settings, sql: str, connection: str | None = None, max_rows: int | None = None,
        allow_write: bool = False) -> dict[str, Any]:
    if max_rows is not None and (isinstance(max_rows, bool) or not isinstance(max_rows, int) or max_rows < 0):
        return _error(
            f"--max-rows must be at least 0, got {max_rows}.",
            "Pass a non-negative integer for --max-rows (0 returns row counts without preview rows).",
        )
    try:
        return _run(settings, sql, connection, max_rows, allow_write)
    except ConfigError as exc:
        return _error(str(exc))
    except EngineError as exc:
        return _error(_scrubbed(settings, connection, sql, exc))


def _scrubbed(settings: Settings, connection: str | None, sql: str, exc: Exception) -> str:
    """An engine error with data values removed (see guard.scrub_error)."""
    try:
        conn = settings.connection(connection)
    except ConfigError:
        return str(exc)
    return guard.scrub_error(settings, conn, sql, dialect_for(conn.engine), str(exc))


def _run(settings: Settings, sql: str, connection: str | None, max_rows: int | None,
         allow_write: bool) -> dict[str, Any]:
    budget = settings.budget
    store = _store(settings)
    conn = settings.connection(connection)
    pre = _preflight_core(settings, sql, connection)
    pre["action"] = "run"
    statement_kind = pre.get("statement", {}).get("kind")

    def finish(status: str, next_step: str, **extra: Any) -> dict[str, Any]:
        pre.update(status=status, next_step=next_step, **extra)
        store.save_receipt(pre)
        return pre

    if pre["status"] == "error":
        return finish("error", pre["next_step"])
    if pre["status"] == "block":
        return finish("block", pre["next_step"])
    if statement_kind == "write":
        conn_allows = bool(conn.params.get("allow_write"))
        if not (allow_write and conn_allows):
            return finish("block", "This statement writes data. It needs allow_write=true on the call AND "
                                   "allow_write = true on the connection in gulliver.toml (set by a human).")

    gate = pre["gate"]
    estimate = pre.get("estimate") or {}
    est_cost = estimate.get("cost_usd")
    rehearsal = store.latest_rehearsal(pre["sql_hash"], conn.name)
    if gate.get("needs_rehearsal") and rehearsal is None:
        return finish("needs_rehearsal", "Call gulliver_rehearse with the same SQL first; this query is big enough "
                                         "that it must be rehearsed before the full run.")
    predicted_cost = None
    predicted_runtime = None
    if rehearsal:
        if rehearsal.get("status") == "block":
            return finish("block", "The last rehearsal predicted this is over budget: "
                          + "; ".join(rehearsal.get("reasons") or []) + ".", rehearsal_id=rehearsal.get("receipt_id"))
        pred = rehearsal.get("prediction") or {}
        predicted_cost = (pred.get("cost_usd") or {}).get("value")
        predicted_runtime = (pred.get("runtime_s") or {}).get("value")
        pre["rehearsal_id"] = rehearsal.get("receipt_id")

    cost_for_gate = max([c for c in (est_cost, predicted_cost) if c is not None], default=None)
    gate["cost_for_gate_usd"] = cost_for_gate
    if predicted_runtime is not None and predicted_runtime > budget.max_runtime_s:
        return finish("block", f"Predicted runtime {predicted_runtime:,.0f}s is over the limit {budget.max_runtime_s:,.0f}s.")
    if cost_for_gate is not None and cost_for_gate > budget.max_query_usd:
        return finish("block", f"Cost {_fmt_usd(cost_for_gate)} is over the per-query limit {_fmt_usd(budget.max_query_usd)}.")
    spent = store.spent_today()["usd"]
    if cost_for_gate is not None and spent + cost_for_gate > budget.day_usd:
        return finish("block", f"Today's budget would be exceeded (spent {_fmt_usd(spent)}, limit {_fmt_usd(budget.day_usd)}).")
    if cost_for_gate is not None and cost_for_gate > budget.approval_over_usd:
        approval = store.find_approval(pre["sql_hash"], conn.name, cost=cost_for_gate)
        if approval is None:
            rid = store.new_id("run")
            pre["receipt_id"] = rid
            return finish("needs_approval",
                          f"Ask the human to approve: they run `gulliver approve {rid}` "
                          f"(cost {_fmt_usd(cost_for_gate)} is over the auto-approve limit "
                          f"{_fmt_usd(budget.approval_over_usd)}). Then call gulliver_run again.",
                          agent=identity.current().agent)
        pre["approval"] = approval

    preview_rows = max(0, min(int(max_rows) if max_rows is not None else budget.max_output_rows, budget.max_output_rows))
    write = statement_kind == "write"
    pre.setdefault("receipt_id", store.new_id("run"))  # known before the run, so the query can carry it as a tag
    with _engine(settings, connection, read_only=not write) as (_, engine):
        loop_guard = _runaway().check(settings, engine, sql, connection=conn.name, sql_hash=pre["sql_hash"], kind="run",
                                 cost=cost_for_gate, bytes_=estimate.get("bytes"), receipt_id=pre["receipt_id"])
        if loop_guard["status"] != "ok":
            return finish(loop_guard["status"], loop_guard["next_step"], **loop_guard["extra"])
        pre.update(loop_guard["extra"])
        try:
            with reservations.reserve(settings, engine, cost=cost_for_gate, kind="run", connection=conn.name,
                                      sql_hash=pre["sql_hash"], timeout_s=budget.max_runtime_s) as hold:
                res = engine.execute(sql.strip().rstrip(";") if write else pre["sql"].rstrip(";"),
                                     preview_rows=preview_rows, timeout_s=budget.max_runtime_s,
                                     max_bytes_billed=engine.max_bytes_for_cost(hold.cap(budget.max_query_usd)))
                cost = res.cost_usd if res.cost_usd is not None else engine.cost_for(res.bytes_processed, res.elapsed_s)
                hold.settle({"kind": "run", "connection": conn.name, "engine": conn.engine, "sql_hash": pre["sql_hash"],
                             "cost_usd": cost, "bytes": res.bytes_processed, "elapsed_s": round(res.elapsed_s, 4),
                             **loop_guard["ledger"]})
        except reservations.OverBudget as exc:
            return finish("block", reservations.next_step(exc), reason=exc.reason)
        except EngineError as exc:
            state = cancel.outcome()
            if state is not None:
                return finish("error", "The run was cancelled. " + cancel.MEANING[state], error=cancel.MESSAGE,
                              reason="cancelled", database_query=state)
            # engines quote the value that failed: scrub it like a preview before the agent or the receipt sees it
            return finish("error", "The run failed (nothing was returned). Read the error, fix the SQL, preflight again.",
                          error=guard.scrub_error(settings, conn, sql, dialect_for(conn.engine), str(exc)))

    actual = {"runtime_s": round(res.elapsed_s, 4), "rows": res.rows, "bytes": res.bytes_processed,
              "cost_usd": round(cost, 6) if cost is not None else None}
    comparison: dict[str, Any] = {}
    if rehearsal:
        from .calibration import METRICS

        pred = rehearsal.get("prediction") or {}
        for key, metric in METRICS.items():
            estimate = pred.get(metric) or {}
            p, a = estimate.get("value"), actual.get(key)
            if p is not None and a is not None:
                confidence = rehearsal.get("confidence") if key == "cost_usd" else estimate.get("confidence")
                comparison[key] = {"predicted": p, "actual": a, "ratio": round(a / p, 3) if p else None,
                                   "low": estimate.get("low"), "high": estimate.get("high"),
                                   "confidence": confidence}
    if comparison:
        pre["predicted_vs_actual"] = comparison
    # the result guard masks, flags and trims the preview before the agent or the receipt sees it
    guarded = guard.guard_preview(settings, conn, res.columns, res.preview, pre)
    # a preview row is keyed by name: of two columns called id only the last value is in it
    repeated = [guarded["columns"][i] for i, c in enumerate(res.columns) if c in res.columns[i + 1:]]
    if repeated and res.preview:
        guarded.setdefault("data_warnings", []).append(
            f"More than one result column is named {', '.join(dict.fromkeys(repeated))}; the preview shows only the "
            "last one. Give each its own alias to see all values.")
    result = finish("warn" if guarded.get("data_warnings") else "ok",
                    guard.run_next_step(guarded, "Done. Show the human the receipt (gulliver_receipt) if they want "
                                                 "proof."),
                    actual=actual, truncated=(res.truncated or len(guarded["preview"]) < len(res.preview)
                                              or bool(guarded.get("truncated_by"))), **guarded)
    if res.notes:
        result["notes"] = (result.get("notes") or []) + res.notes
    return result


# -- receipts and approvals ------------------------------------------------------------
def get_receipt(settings: Settings, receipt_id: str, fmt: str = "markdown") -> dict[str, Any]:
    from .receipts import render_html, render_markdown

    store = _store(settings)
    if receipt_id in ("latest", "last"):
        all_receipts = store.receipts()
        rec = all_receipts[0] if all_receipts else None
    else:
        rec = store.load_receipt(receipt_id)
    if rec is None:
        return _error(f"No receipt '{receipt_id}'.", "Use the receipt_id returned by preflight, rehearse or run.")
    if fmt == "json":
        return {"status": "ok", "receipt": rec, "next_step": "Share it with the human if they asked for proof."}
    if fmt == "html":
        return {"status": "ok", "receipt_id": rec.get("receipt_id"), "html": render_html(rec),
                "next_step": "Send this HTML page to the human if they asked for proof."}
    return {"status": "ok", "receipt_id": rec.get("receipt_id"), "markdown": render_markdown(rec),
            "next_step": "Show this markdown to the human."}


def list_receipts(settings: Settings, limit: int = 20, status: str | None = None,
                  action: str | None = None, connection: str | None = None) -> dict[str, Any]:
    """Return a compact summary of recent receipts.

    The full receipt stays in the store; list output is intentionally limited to
    metadata and the beginning of the SQL so it is safe and useful for finding
    a receipt ID without exposing stored preview rows.
    """
    if limit < 1:
        return _error("--limit must be at least 1.", "Use a positive limit, for example --limit 20.")

    all_receipts = _store(settings).receipts()
    receipts = all_receipts
    if status is not None:
        receipts = [rec for rec in receipts if rec.get("status") == status]
    if action is not None:
        receipts = [rec for rec in receipts if rec.get("action") == action]
    if connection is not None:
        receipts = [rec for rec in receipts if rec.get("connection") == connection]

    summaries = []
    for rec in receipts[:limit]:
        sql = str(rec.get("sql") or "").strip().replace("\n", " ")
        summaries.append({
            "receipt_id": rec.get("receipt_id"),
            "created_at": rec.get("created_at"),
            "action": rec.get("action"),
            "status": rec.get("status"),
            "connection": rec.get("connection"),
            "sql_preview": sql[:120],
        })

    active_filters = [f"--{name} {value!r}" for name, value in
                      (("status", status), ("action", action), ("connection", connection)) if value is not None]
    if not all_receipts and not active_filters:
        next_step = "Run gulliver preflight, rehearse or run first; each writes a receipt."
        message = "No receipts yet."
    elif not summaries:
        filter_fields = (
            ("status", "Statuses", status),
            ("action", "Actions", action),
            ("connection", "Connections", connection),
        )
        hints = []
        for field, label, value in filter_fields:
            if value is None:
                continue
            existing = sorted({str(rec.get(field)) for rec in all_receipts if rec.get(field)})
            values_str = ", ".join(existing) if existing else "none"
            hints.append(f"{label} in your receipts: {values_str}.")
        if not hints:
            existing = sorted({str(rec.get("status")) for rec in all_receipts if rec.get("status")})
            values_str = ", ".join(existing) if existing else "none"
            hints.append(f"Statuses in your receipts: {values_str}.")
        next_step = " ".join(hints)
        message = f"No receipts match {', '.join(active_filters)}."
    else:
        next_step = "Use a receipt_id with `gulliver receipt` to inspect the full receipt."
        message = None

    result: dict[str, Any] = {
        "status": "ok",
        "receipts": summaries,
        "next_step": next_step,
    }
    if message is not None:
        result["message"] = message

    return result


def _requester_for(rec: dict[str, Any]) -> str:
    runaway = rec.get("runaway")
    caller = rec.get("caller")
    for candidate in (
        rec.get("agent"),
        runaway.get("agent") if isinstance(runaway, dict) else None,
        caller.get("agent") if isinstance(caller, dict) else None,
        rec.get("requester"),
    ):
        if isinstance(candidate, str) and candidate.strip():
            return identity.clean(candidate) or "unknown"
    return "unknown"


def _sql_one_line(sql: Any, limit: int = 80) -> str:
    text = " ".join(str(sql or "").split())
    text = "".join(c if c.isprintable() else " " for c in text)
    if len(text) > limit:
        return text[: limit - 3].rstrip() + "..."
    return text


def list_pending_approvals(settings: Settings, connection: str | None = None) -> dict[str, Any]:
    """Return pending human approval requests (newest first) without mutating state or exposing row previews."""
    from .store import APPROVAL_TTL, _parse_utc, _request_cost, iso

    pending_receipts = _store(settings).pending_approvals(connection=connection)
    items: list[dict[str, Any]] = []
    for rec in pending_receipts:
        created_dt = _parse_utc(rec.get("created_at"))
        cost = _request_cost(rec)
        reason = rec.get("reason")
        if not reason and cost is not None:
            reason = "cost"
        items.append({
            "receipt_id": rec.get("receipt_id"),
            "created_at": rec.get("created_at"),
            "expires_at": iso(created_dt + APPROVAL_TTL) if created_dt is not None else None,
            "requester": _requester_for(rec),
            "connection": rec.get("connection"),
            "action": rec.get("action"),
            "reason": reason,
            "estimated_cost_usd": cost,
            "sql_preview": _sql_one_line(rec.get("sql")),
        })

    if not items:
        message = (f"No pending approvals for connection {connection!r}."
                   if connection is not None else "No pending approvals.")
        return {
            "status": "ok",
            "pending": [],
            "count": 0,
            "message": message,
            "next_step": "Nothing to approve right now.",
        }

    first_id = items[0]["receipt_id"]
    return {
        "status": "ok",
        "pending": items,
        "count": len(items),
        "next_step": f"gulliver approve {first_id}",
    }


def approve(settings: Settings, receipt_id: str, note: str = "") -> dict[str, Any]:
    store = _store(settings)
    try:
        approval = store.approve(receipt_id, note)
    except FileNotFoundError as exc:
        return _error(str(exc))
    return {"status": "ok", "approval": approval,
            "next_step": "The agent may now call gulliver_run with the same SQL (valid for 24 hours)."}
