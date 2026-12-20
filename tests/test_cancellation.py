"""Tests for cooperative cancellation, :mod:`custodes.cancellation`.

A cancellation must end the operation promptly with
:class:`~custodes.errors.OperationCancelled`, wherever the operation is: in a
Z3 query, in the sandbox, or in Custodes' own Python work (the concrete
evaluation of clauses on sampled inputs).  A cancelled operation never returns
a verdict.

Where a cancellation lands is controlled without timing: the tokens below are
real :class:`~custodes.cancellation.CancellationToken` subclasses that cancel
themselves at a chosen point of the operation (at their n-th check, after the
n-th Z3 query, or as a query registers its interrupter), and
:class:`CancelAfterRun` passes the jobs to the real sandbox and cancels the
token once they have run.  Every verdict and every query comes from the real
engines, the real Z3 and real subprocesses.  The one bound on wall-clock time
is a hang guard far above what the cancelled work needs and far below what the
uncancelled work takes.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import Any, TypeVar

import pytest
import z3

from custodes import api, solver
from custodes.bench.schema import RewardBreakdown
from custodes.cancellation import CancellationToken, cancellation_scope, check_cancelled
from custodes.config import AuditConfig
from custodes.errors import OperationCancelled
from custodes.ir.evaluator import MAX_QUANTIFIER_RANGE, evaluate
from custodes.ir.parser import parse_expression
from custodes.ir.schema import INT
from custodes.reporting.models import AnalysisMode, EquivalenceReport, VerificationStatus
from custodes.runtime.base import ExecOutcome, ExecutionJob
from custodes.runtime.sandbox import SubprocessExecutor

T = TypeVar("T")

CONFIG = AuditConfig(timeout_ms=10_000, dynamic_samples=12)
"""Generous solver timeout; few dynamic samples."""

HANG_GUARD_S = 300.0
"""Hang guard (not a timing assertion) for a cancelled query whose timeout is an hour."""

HEADER = "from custodes import ensures, requires\n\n\n"

DIGITS = (
    HEADER
    + f"""\
@requires("n >= 0")
@ensures("forall('k', 0, {MAX_QUANTIFIER_RANGE}, result + k >= k)")
@ensures("forall('k', 0, {MAX_QUANTIFIER_RANGE}, result * k >= 0)")
def digits(n: int) -> int:
    return len(str(n))
"""
)
"""Dynamic mode (``str`` has no translation); each sample costs two million clause evaluations."""

DIGITS_WITHOUT_POSTCONDITIONS = (
    HEADER
    + """\
@requires("n >= 0")
def digits(n: int) -> int:
    return len(str(n))
"""
)
"""Dynamic mode with nothing to evaluate after the run: no checkpoint inside the engine."""

WITHDRAW = (
    HEADER
    + """\
@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= balance, result == balance - amount)")
@ensures("implies(amount > balance, result == balance)")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
)

WEAK_WITHDRAW = (
    HEADER
    + """\
@requires("balance >= 0")
@requires("amount > 0")
@ensures("result >= 0")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""
)


# ---------------------------------------------------------------------------
# Tokens that cancel themselves at a chosen point
# ---------------------------------------------------------------------------


class CancelAtCheck(CancellationToken):
    """Cancelled at its ``at``-th check, which therefore raises (``None``: never); counts checks."""

    def __init__(self, at: int | None) -> None:
        super().__init__()
        self.at = at
        self.checks = 0

    def raise_if_cancelled(self) -> None:
        self.checks += 1
        if self.checks == self.at:
            self.cancel()
        super().raise_if_cancelled()


class CancelAfterQuery(CancellationToken):
    """Cancelled right after the check that follows its ``after``-th Z3 query; counts queries.

    That check passes, so the cancellation lands after the query has been
    answered, as if :meth:`cancel` had been called from another thread at that
    moment.
    """

    def __init__(self, after: int | None) -> None:
        super().__init__()
        self.after = after
        self.queries = 0
        self._answered = False

    @contextmanager
    def interrupter(self, interrupt: Callable[[], object]) -> Iterator[None]:
        with super().interrupter(interrupt):
            yield
        self.queries += 1
        self._answered = True

    def raise_if_cancelled(self) -> None:
        super().raise_if_cancelled()
        if self._answered:
            self._answered = False
            if self.queries == self.after:
                self.cancel()


class CancelledOnRegistration(CancellationToken):
    """Cancelled just as a blocking call registers its interrupter.

    This is the race where :meth:`cancel`, called from another thread, lands
    after the solver's check and before Z3 has started searching.
    """

    @contextmanager
    def interrupter(self, interrupt: Callable[[], object]) -> Iterator[None]:
        self.cancel()
        with super().interrupter(interrupt):
            yield


class CancelAfterRun:
    """The real sandbox; ``token`` is cancelled once the jobs have run (a pass-through)."""

    def __init__(self, config: AuditConfig, token: CancellationToken) -> None:
        self._inner = SubprocessExecutor(config)
        self._token = token
        self.runs = 0

    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]:
        outcomes = self._inner.run(jobs)
        self.runs += 1
        self._token.cancel()
        return outcomes


def in_scope(token: CancellationToken, work: Callable[[], T]) -> T:
    with cancellation_scope(token):
        return work()


# ---------------------------------------------------------------------------
# Concrete evaluation (finding CANCEL-1)
# ---------------------------------------------------------------------------


def test_a_long_quantifier_stops_at_a_cancellation() -> None:
    """The evaluator checks the token while it walks a quantifier's range.

    Without a scope the same evaluation runs to the end of its million indices.
    """
    expr = parse_expression(
        f"forall('k', 0, {MAX_QUANTIFIER_RANGE}, n + k >= k)", {"n": INT}, as_condition=True
    )
    token = CancelAtCheck(at=3)
    with pytest.raises(OperationCancelled):
        in_scope(token, lambda: evaluate(expr, {"n": 1}))
    assert token.checks == 3  # the third check raised, far before the end of the range
    assert evaluate(expr, {"n": 1}) is True


def test_clause_evaluation_does_not_start_once_cancelled() -> None:
    expr = parse_expression("n > 0", {"n": INT}, as_condition=True)
    token = CancellationToken()
    token.cancel()
    with pytest.raises(OperationCancelled):
        in_scope(token, lambda: evaluate(expr, {"n": 1}))


def test_a_cancellation_after_the_sandbox_run_stops_the_concrete_checks() -> None:
    """The cancellation lands when the samples have run and their outputs are being checked.

    Without it, the check of the samples against the two quantified
    postconditions takes minutes; with it, ``verify_source`` raises at the next
    clause evaluation instead of returning ``VERIFIED_BOUNDED``.
    """
    token = CancellationToken()
    executor = CancelAfterRun(CONFIG, token)
    with pytest.raises(OperationCancelled):
        in_scope(token, lambda: api.verify_source(DIGITS, config=CONFIG, executor=executor))
    assert executor.runs == 1  # the samples did run; the cancellation came afterwards


# ---------------------------------------------------------------------------
# A cancelled operation never returns a verdict (finding CANCEL-2)
# ---------------------------------------------------------------------------


def test_a_cancellation_after_the_last_engine_check_is_not_returned_as_a_verdict() -> None:
    """Nothing is evaluated after this run, so only the use case's final check sees the cancel."""
    report = api.verify_source(DIGITS_WITHOUT_POSTCONDITIONS, config=CONFIG)
    assert [(r.status, r.mode) for r in report] == [
        (VerificationStatus.VERIFIED_BOUNDED, AnalysisMode.DYNAMIC)
    ]
    token = CancellationToken()
    executor = CancelAfterRun(CONFIG, token)
    with pytest.raises(OperationCancelled):
        in_scope(
            token,
            lambda: api.verify_source(
                DIGITS_WITHOUT_POSTCONDITIONS, config=CONFIG, executor=executor
            ),
        )
    assert executor.runs == 1


def test_a_cancellation_after_the_last_query_of_a_diff_is_not_returned_as_a_verdict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The diff's last Z3 query has been answered when the cancellation lands.

    As for the score below, the cancellation is placed just after the real
    equivalence check returns, not after a query count taken from an earlier
    run (which a time limit reached under load could change).
    """
    report = api.diff_sources(WITHDRAW, WEAK_WITHDRAW, fn_name="withdraw")
    assert report.status.value == "inequivalent"
    token = CancelAfterQuery(after=None)
    statuses: list[str] = []
    real_check = api.check_equivalence

    def check_then_cancel(*args: Any, **kwargs: Any) -> EquivalenceReport:
        checked = real_check(*args, **kwargs)
        statuses.append(checked.status.value)
        token.cancel()
        return checked

    monkeypatch.setattr(api, "check_equivalence", check_then_cancel)
    with pytest.raises(OperationCancelled):
        in_scope(token, lambda: api.diff_sources(WITHDRAW, WEAK_WITHDRAW, fn_name="withdraw"))
    assert statuses == ["inequivalent"]  # the verdict was reached, then not returned
    assert token.queries > 0


def test_a_cancellation_after_the_last_query_of_a_score_is_not_returned_as_a_reward(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cancellation lands once the real scoring has answered its last query.

    The scoring work runs unchanged; only the moment of the cancellation is
    fixed, just after the reward has been computed.  (Counting queries in a
    first run and cancelling a second run after as many would depend on both
    runs taking the same path, which a solver or sandbox time limit reached
    under machine load can change.)
    """
    reward = in_scope(
        CancellationToken(),
        lambda: api.score_sources(WEAK_WITHDRAW, WITHDRAW, "withdraw", config=CONFIG),
    )
    assert reward.total_reward < 1.0
    token = CancelAfterQuery(after=None)
    computed: list[float] = []
    real_reward = api.compute_rlvr_reward

    def reward_then_cancel(*args: Any, **kwargs: Any) -> RewardBreakdown:
        breakdown = real_reward(*args, **kwargs)
        computed.append(breakdown.total_reward)
        token.cancel()
        return breakdown

    monkeypatch.setattr(api, "compute_rlvr_reward", reward_then_cancel)
    with pytest.raises(OperationCancelled):
        in_scope(
            token, lambda: api.score_sources(WEAK_WITHDRAW, WITHDRAW, "withdraw", config=CONFIG)
        )
    assert computed == [reward.total_reward]  # the reward was computed, then not returned
    assert token.queries > 0


# ---------------------------------------------------------------------------
# Z3 queries (finding CANCEL-4)
# ---------------------------------------------------------------------------


def _fermat() -> list[z3.BoolRef]:
    x, y, z = z3.Ints("x y z")
    return [x > 1, y > 1, z > 1, x * x * x + y * y * y == z * z * z]


def test_a_cancellation_just_before_z3_starts_searching_is_not_lost() -> None:
    """Z3 ignores an interrupt that arrives before ``check()`` has started.

    The token is cancelled as the query registers its interrupter (after the
    solver's own check).  The query must still stop at once, not run to its
    one-hour timeout.
    """
    hour = AuditConfig(timeout_ms=3_600_000)
    outcome: list[str] = []

    def work() -> None:
        try:
            in_scope(CancelledOnRegistration(), lambda: solver.check(_fermat(), hour))
        except OperationCancelled:
            outcome.append("cancelled")
        else:
            outcome.append("answered")

    thread = threading.Thread(target=work, daemon=True)
    thread.start()
    thread.join(timeout=HANG_GUARD_S)
    assert not thread.is_alive(), "the cancelled query kept running"
    assert outcome == ["cancelled"]


def test_the_interrupting_thread_has_ended_when_a_cancelled_query_returns() -> None:
    """Its thread is joined, so the query's own thread frees the context it interrupted
    (not the interrupting thread, at a moment unrelated to the engine's Z3 work)."""
    hour = AuditConfig(timeout_ms=3_600_000)
    with pytest.raises(OperationCancelled):
        in_scope(CancelledOnRegistration(), lambda: solver.check(_fermat(), hour))
    assert interrupting_threads() == []


def interrupting_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "custodes-z3-interrupt"]


def test_finishing_an_interrupter_waits_for_its_thread_and_a_late_call_starts_none() -> None:
    ctx = z3.Context()
    interrupter = solver._Z3Interrupter(ctx)
    interrupter()  # a cancellation: the thread interrupts ctx until finish()
    assert len(interrupting_threads()) == 1
    interrupter.finish()
    assert interrupting_threads() == []  # joined: ctx is freed by this thread
    interrupter()  # a cancel() that raced with the end of the query
    assert interrupting_threads() == []


def test_an_uncancelled_query_is_answered_and_the_interrupter_is_gone() -> None:
    """The repeated interrupt only starts on a cancellation and ends with the query."""
    token = CancellationToken()
    x = z3.Int("x")
    before = threading.active_count()
    assert in_scope(token, lambda: solver.check([x > 0, x < 3], CONFIG)).status.value == "sat"
    assert threading.active_count() == before
    check_cancelled()  # outside the scope: nothing to cancel
