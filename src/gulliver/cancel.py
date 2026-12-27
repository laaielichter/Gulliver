"""Stopping the engine when the MCP client cancels a tool call.

A tool call runs in a worker thread. When the client sends `notifications/cancelled`, the server stops waiting,
but the thread (and the query in the database) would run on. A CancelToken connects the two: engines opened
during the call attach themselves, and cancelling the token interrupts whatever they are running."""

from __future__ import annotations

import contextvars
import threading
from typing import Any

MESSAGE = "Cancelled by the client."


# What Engine.interrupt() can say about the query in the database, from best to worst.
STOPPED = "stopped"                 # checked: the database no longer runs it
REQUESTED = "requested"             # the database accepted the request; nobody checked the result
UNKNOWN = "unknown"                 # the request failed, or the query was still running when the check gave up
UNSUPPORTED = "unsupported"         # this engine cannot stop a query: it runs on
NOTHING = "nothing_running"
_WORST_FIRST = (UNSUPPORTED, UNKNOWN, REQUESTED, STOPPED, NOTHING)


class CancelToken:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._engines: list[Any] = []
        self._done = threading.Event()
        self.cancelled = False
        self.outcome: str | None = None

    def attach(self, engine: Any) -> None:
        with self._lock:
            self._engines.append(engine)

    def detach(self, engine: Any) -> None:
        with self._lock:
            if engine in self._engines:
                self._engines.remove(engine)

    def cancel(self) -> None:
        """Mark the call as cancelled and interrupt every engine it has open. Safe from any thread. It returns when
        the engines have answered, which can take seconds when they check that the query is gone."""
        with self._lock:
            self.cancelled = True
            engines = list(self._engines)
        found = []
        for engine in engines:
            try:
                found.append(engine.interrupt() or UNKNOWN)
            except Exception:  # best effort: a failed interrupt must not hide the cancellation
                found.append(UNKNOWN)
        self.outcome = min(found, key=_WORST_FIRST.index, default=NOTHING)
        self._done.set()

    def cancel_in_background(self) -> None:
        """cancel() without waiting for the databases; `cancelled` is true at once."""
        with self._lock:
            self.cancelled = True
        threading.Thread(target=self.cancel, name="gulliver-cancel", daemon=True).start()

    def wait(self, timeout_s: float) -> str:
        """What happened to the queries, as soon as that is known."""
        self._done.wait(timeout_s)
        return self.outcome or UNKNOWN


_CURRENT: contextvars.ContextVar[CancelToken | None] = contextvars.ContextVar("gulliver_cancel", default=None)


def current() -> CancelToken | None:
    return _CURRENT.get()


def use(token: CancelToken) -> contextvars.Token:
    """Make `token` the token of this context (worker threads started from it inherit it)."""
    return _CURRENT.set(token)


def reset(marker: contextvars.Token) -> None:
    _CURRENT.reset(marker)


def cancelled() -> bool:
    token = _CURRENT.get()
    return bool(token is not None and token.cancelled)


WAIT_S = 20.0


def outcome() -> str | None:
    """For a call that was cancelled: what became of its query in the database. None when it was not cancelled."""
    token = _CURRENT.get()
    return token.wait(WAIT_S) if token is not None and token.cancelled else None


MEANING = {
    STOPPED: "The database confirmed that the query has stopped.",
    REQUESTED: "The database accepted the request to stop the query; Gulliver could not check that it did.",
    UNKNOWN: "Gulliver could not confirm that the query stopped. It may still be running and may still cost money: "
             "check the running queries in the database.",
    UNSUPPORTED: "This engine cannot stop a query, so it may still be running.",
    NOTHING: "No query was running in the database.",
}
