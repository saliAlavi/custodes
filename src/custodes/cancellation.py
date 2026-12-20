"""Cooperative cancellation of a running audit (used by the MCP server).

A caller that may abandon an operation (the MCP server, when a client cancels
a request or disconnects) creates a :class:`CancellationToken` and runs the
operation inside :func:`cancellation_scope`.  When it later calls
:meth:`CancellationToken.cancel` (from any thread), the operation ends
promptly with :class:`~custodes.errors.OperationCancelled`:

* :mod:`custodes.solver` checks the token before and after every Z3 query and
  interrupts the query that is running (``z3.Context.interrupt``, repeated
  until Z3 has stopped, because Z3 drops an interrupt that arrives just before
  its search starts);
* :class:`~custodes.runtime.sandbox.SubprocessExecutor` kills the worker
  process it is waiting for (and the processes user code started);
* :mod:`custodes.ir.evaluator` checks the token before every concrete
  evaluation and while it walks a quantifier's range, so the engines' checks
  of sampled outputs against the clauses stop too;
* :mod:`custodes.api` checks the token between functions and engines, and once
  more before a use case returns its result.

Nothing that ran before the cancellation is reported: the operation raises
instead of returning a partial result, so a cancellation can never be mistaken
for a verdict.  Without a scope (the CLI, the benchmark, library calls) every
check is a no-op and nothing changes.

The token is held in a :class:`contextvars.ContextVar`, so it belongs to the
thread (or task) that entered the scope; worker threads started inside the
operation do not inherit it.  This module imports neither Z3 nor pydantic.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar

from custodes.errors import OperationCancelled

__all__ = [
    "CancellationToken",
    "cancellation_scope",
    "check_cancelled",
    "current_token",
]

_CURRENT: ContextVar[CancellationToken | None] = ContextVar(
    "custodes_cancellation_token", default=None
)


class CancellationToken:
    """A one-way flag that asks an operation to stop, plus the actions that stop it now.

    :meth:`cancel` may be called from any thread, any number of times.  Code
    that blocks (a Z3 query, waiting for a worker process) registers an
    *interrupter* with :meth:`interrupter` for the duration of the blocking
    call; :meth:`cancel` calls every registered interrupter once.
    """

    def __init__(self) -> None:
        """Create a token that is not cancelled."""
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._interrupters: dict[int, Callable[[], object]] = {}
        self._next_key = 0

    @property
    def cancelled(self) -> bool:
        """Whether :meth:`cancel` has been called."""
        return self._event.is_set()

    def cancel(self) -> None:
        """Ask the operation to stop and call the registered interrupters (idempotent).

        An interrupter that raises is ignored: cancelling must not fail, and
        the operation still stops at its next check.
        """
        with self._lock:
            if self._event.is_set():
                return
            self._event.set()
            interrupters = list(self._interrupters.values())
        for interrupt in interrupters:
            _call_quietly(interrupt)

    def raise_if_cancelled(self) -> None:
        """Raise :class:`~custodes.errors.OperationCancelled` once :meth:`cancel` was called."""
        if self._event.is_set():
            raise OperationCancelled("the operation was cancelled")

    @contextmanager
    def interrupter(self, interrupt: Callable[[], object]) -> Iterator[None]:
        """Call ``interrupt`` if the token is cancelled while the ``with`` block runs.

        If the token is already cancelled, ``interrupt`` is called at once.  It
        runs in the thread that cancels, so it must be safe to call from
        another thread (``z3.Context.interrupt`` and ``Popen.kill`` are).
        """
        with self._lock:
            key = self._next_key
            self._next_key += 1
            self._interrupters[key] = interrupt
            already = self._event.is_set()
        if already:
            _call_quietly(interrupt)
        try:
            yield
        finally:
            with self._lock:
                self._interrupters.pop(key, None)


def _call_quietly(interrupt: Callable[[], object]) -> None:
    """Call ``interrupt``, ignoring any error (see :meth:`CancellationToken.cancel`)."""
    with suppress(Exception):  # best effort: the operation still stops at its next check
        interrupt()


@contextmanager
def cancellation_scope(token: CancellationToken) -> Iterator[CancellationToken]:
    """Make ``token`` the current token of this thread/task while the block runs."""
    reset = _CURRENT.set(token)
    try:
        yield token
    finally:
        _CURRENT.reset(reset)


def current_token() -> CancellationToken | None:
    """The token of the innermost :func:`cancellation_scope`, or ``None`` outside any."""
    return _CURRENT.get()


def check_cancelled() -> None:
    """Raise :class:`~custodes.errors.OperationCancelled` if the current token is cancelled."""
    token = _CURRENT.get()
    if token is not None:
        token.raise_if_cancelled()
