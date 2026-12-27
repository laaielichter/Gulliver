"""Budget holds, so agents that work at the same time cannot spend the same dollar twice.

The ledger only knows what a query cost once it is done. Ten agents that start together would all read the same
"spent today" and all pass the gate. So every execution on an engine that bills money first takes a hold:

  reserve()   under one lock: ledger + holds of running queries + this query must fit every limit, then the hold
              is written. Two callers can never both take the last dollar.
  settle()    under the same lock: the real cost goes into the ledger and the hold disappears.
  recovery    a hold whose process died, or that is past its deadline, is booked in the ledger as spent
              (`kind: interrupted`, `assumed: true`): the warehouse may well have billed a query nobody recorded.

Holds live in <state>/reservations.json. They cover everyone who shares that state folder, not other machines.
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

from . import cancel
from .audit import _locked
from .config import ConfigError, Settings
from .identity import current
from .store import Store, iso, now_utc, parse_iso

GRACE_S = 120.0     # after the query's own time limit: closing the job, fetching the last rows, writing the ledger


class OverBudget(Exception):
    """This execution does not fit next to what is spent and what other running queries hold."""

    def __init__(self, reason: str, message: str, reserved_usd: float = 0.0):
        super().__init__(message)
        self.reason = reason
        self.reserved_usd = reserved_usd


@dataclass
class Hold:
    """What one execution may spend. `settle` records what it really cost."""

    store: Store
    id: str | None = None                # None: a free engine, nothing is held
    usd: float = 0.0
    allowance_usd: float | None = None   # everything that is still free under the limits, this hold included
    settled: bool = field(default=False, init=False)

    def cap(self, max_query_usd: float) -> float:
        """The hard stop to give the engine: the per-query limit, or less when less is left."""
        return max_query_usd if self.allowance_usd is None else min(max_query_usd, self.allowance_usd)

    def settle(self, entry: dict[str, Any]) -> None:
        if self.id is None:
            self.store.record_spend(entry)
        else:
            with _book(self.store) as book:
                self.store.record_spend(entry)
                book.pop(self.id, None)
        self.settled = True


def _path(store: Store) -> Path:
    return store.root / "reservations.json"


@contextmanager
def _book(store: Store) -> Iterator[dict[str, dict[str, Any]]]:
    """The open holds, under the lock. Changes are written back when the block ends without an error."""
    path = _path(store)
    store._ensure()
    with _locked(path):
        holds = _load(path)
        before = json.dumps(holds, sort_keys=True)
        yield holds
        if json.dumps(holds, sort_keys=True) != before:
            tmp = path.with_name(f"{path.name}.{secrets.token_hex(4)}.tmp")
            tmp.write_text(json.dumps(holds, indent=2), encoding="utf-8")
            for attempt in range(20):
                try:
                    os.replace(tmp, path)
                    break
                except PermissionError:      # Windows: a reader has the file open for a moment
                    if attempt == 19:
                        raise
                    time.sleep(0.02)


def _load(path: Path) -> dict[str, dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        # guessing "nothing is held" could overspend, so stop
        raise ConfigError(f"The budget reservations file is damaged: {path}. When no query is running, a human can "
                          "delete it.")
    return data


def _orphaned(hold: dict[str, Any]) -> bool:
    try:
        if parse_iso(hold["expires_at"]) <= now_utc():
            return True
        same_host = hold.get("host") == socket.gethostname()
        pid = int(hold["pid"])
    except (KeyError, TypeError, ValueError):
        return True
    if not same_host or os.name != "posix":     # os.kill(pid, 0) would end the process on Windows
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except OSError:
        return False
    return False


def _recover(store: Store, holds: dict[str, dict[str, Any]]) -> None:
    from .audit import append

    for hold_id in [k for k, v in holds.items() if _orphaned(v)]:
        hold = holds.pop(hold_id)
        # stamped with the agent that held it, not with the caller that found it
        append(store.ledger_path, {
            "at": iso(now_utc()), **{k: hold[k] for k in ("agent", "session", "task") if hold.get(k)},
            "kind": "interrupted", "assumed": True, "connection": hold.get("connection"),
            "engine": hold.get("engine"), "sql_hash": hold.get("sql_hash"), "cost_usd": hold.get("usd") or 0.0,
            "started_at": hold.get("at"), "hold": hold_id,
            **({"database_query": hold["database_query"]} if hold.get("database_query") else {})})


def _sum(items: Any, key: str = "usd") -> float:
    return sum(float(i.get(key) or 0.0) for i in items)


def _limits(settings: Settings, store: Store, holds: dict[str, dict[str, Any]]) -> list[tuple[str, str, float, float, float]]:
    """(reason, name, limit, spent, held by others) for every money limit that applies to this caller."""
    from .runaway import agent_limit, read_ledger

    budget, ident, today = settings.budget, current(), now_utc().date()
    entries = read_ledger(store)
    todays = [e for e in entries if e["_at"].date() == today]
    open_ = list(holds.values())
    out = [("day_budget", "today's budget", budget.day_usd, _sum(todays, "cost_usd"), _sum(open_))]
    if budget.session_usd and ident.session:
        out.append(("session_budget", "this session's budget", budget.session_usd,
                    _sum((e for e in entries if e.get("session") == ident.session), "cost_usd"),
                    _sum(h for h in open_ if h.get("session") == ident.session)))
    limit = agent_limit(settings, ident.agent)
    if limit:
        out.append(("agent_budget", f"the daily budget of agent '{ident.agent}'", limit,
                    _sum((e for e in todays if e.get("agent") == ident.agent), "cost_usd"),
                    _sum(h for h in open_ if h.get("agent") == ident.agent)))
    return out


@contextmanager
def reserve(settings: Settings, engine: Any, *, cost: float | None, kind: str, connection: str, sql_hash: str,
            timeout_s: float) -> Iterator[Hold]:
    """Hold `cost` for one execution. Raises OverBudget (nothing is held) when it does not fit.

    An unknown cost cannot be checked, but it does hold up to the per-query limit so that others see it. On an
    engine that bills nothing this does nothing. Call `hold.settle(ledger_entry)` after the query."""
    store = Store(settings.state_dir)
    if not engine.billed and not cost:
        yield Hold(store)
        return
    ident = current()
    from .core import _fmt_usd

    need = float(cost or 0.0)
    refused: OverBudget | None = None
    with _book(store) as holds:
        _recover(store, holds)
        room = None
        for reason, name, limit, spent, held in _limits(settings, store, holds):
            left = limit - spent - held
            if need > left + 1e-9 or (cost is None and left <= 0):
                message = f"{name}: spent {_fmt_usd(spent)}"
                if held:
                    message += f" + {_fmt_usd(held)} held by queries that are running now"
                message += f" + {_fmt_usd(need)} for this query > {_fmt_usd(limit)}"
                waiting = bool(held) and spent + need <= limit + 1e-9 and spent < limit
                refused = OverBudget("budget_reserved" if waiting else reason, message, held)
                break
            room = left if room is None else min(room, left)
        usd = need if cost is not None else min(settings.budget.max_query_usd, room or 0.0)
        hold = Hold(store, f"hold-{secrets.token_hex(8)}", usd, room)
        if refused is None:
            now = now_utc()
            holds[str(hold.id)] = {
                "usd": round(usd, 9), "kind": kind, "connection": connection, "engine": engine.name,
                "sql_hash": sql_hash, **ident.fields(), "pid": os.getpid(), "host": socket.gethostname(),
                "at": iso(now), "expires_at": iso(now + timedelta(seconds=timeout_s + GRACE_S))}
    if refused is not None:      # after the block, so that recovered holds are written away first
        raise refused
    started = time.monotonic()
    try:
        yield hold
    except BaseException:
        # A query that was refused or failed costs nothing or next to nothing. One that was stopped half-way
        # (cancelled, timed out, interrupted) may still be billed, and nobody will report how much.
        if not hold.settled:
            stopped = cancel.cancelled() or time.monotonic() - started >= timeout_s
            _drop(store, hold, assume_spent=stopped)
        raise
    if not hold.settled:
        _drop(store, hold, assume_spent=False)


def _drop(store: Store, hold: Hold, assume_spent: bool) -> None:
    state = cancel.outcome() if assume_spent else None     # may wait for the database: not while holding the lock
    with _book(store) as holds:
        entry = holds.get(hold.id or "")
        if entry is None:
            return
        if assume_spent:
            if state is not None:
                entry["database_query"] = state
            entry["expires_at"] = iso(now_utc() - timedelta(seconds=1))
            _recover(store, holds)
        else:
            holds.pop(hold.id, None)


def held_by(settings: Settings, agent: str, session: str | None) -> float:
    """Held by this agent, or by this session when that is more (as the velocity limit counts)."""
    holds = list(_load(_path(Store(settings.state_dir))).values())
    mine = _sum(h for h in holds if h.get("agent") == agent)
    return max(mine, _sum(h for h in holds if session and h.get("session") == session))


def open_holds(settings: Settings) -> dict[str, Any]:
    """What is held right now, for `gulliver status`. Reads only; orphans are counted until the next reserve."""
    try:
        holds = _load(_path(Store(settings.state_dir)))
    except (OSError, ValueError):
        return {"usd": None, "queries": None}
    return {"usd": round(_sum(holds.values()), 6), "queries": len(holds)}


def next_step(exc: OverBudget) -> str:
    if exc.reason == "budget_reserved":
        return (f"Wait for the running queries, then call again: {exc}. If they turn out cheaper than their estimate, "
                "there is room.")
    return f"The budget is used up ({exc}). Stop and tell the human; a higher limit is their call."
