"""Unit tests for the RLVR reward, the benchmark models and the runner (SPECS.md §7).

Covers :mod:`custodes.bench.reward` (SPECS.md §7.2, ADR 0009, ADR 0011 §5/§6),
:mod:`custodes.bench.schema` and :mod:`custodes.bench.runner` on small inline
tasks: the starter dataset is tested by ``tests/test_bench_and_reward.py``.

Every reward comes from real engine runs: real Z3 queries and the real sandbox
(:class:`~custodes.runtime.sandbox.SubprocessExecutor`).  Nothing is mocked.
Undecided solver answers are produced honestly, either with a semiprime that
Z3 cannot factor within the timeout or with a sandbox that cannot run anything
(its interpreter cannot be started, or, where the platform allows it, its memory
limit is below what the worker needs).

Z3's answers to quantified queries can depend on earlier queries in the same
process (ADR 0010).  These specs are quantifier-free, and the determinism test
compares runs in fresh interpreters (``run_tasks(..., jobs=2)``).
"""

from __future__ import annotations

import doctest
import json
import sys
from collections.abc import Sequence
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from custodes.adapters.python_adapter import implementation_from_source, load_python_source
from custodes.bench import reward as reward_module
from custodes.bench import runner as runner_module
from custodes.bench import schema as schema_module
from custodes.bench.reward import (
    GATE_SIGNATURE_MISMATCH,
    GATE_SPEC_PARSE_ERROR,
    GATE_UNDECIDED_PREFIX,
    compute_rlvr_reward,
)
from custodes.bench.runner import (
    TRAP_REWARD_THRESHOLD,
    evaluate_task,
    load_suite,
    parse_suite,
    run_tasks,
    score_candidates,
    trap_caught,
)
from custodes.bench.schema import (
    BenchTask,
    Domain,
    ParamSpec,
    RewardBreakdown,
    Signature,
    SpecSource,
    SuiteReport,
    TaskResult,
    TrapKind,
    TrapResult,
)
from custodes.config import AuditConfig
from custodes.errors import AdapterError, SignatureMismatchError, SpecParseError
from custodes.ir.parser import build_spec, parse_signature
from custodes.ir.schema import INT, SpecIR, SpecMeta, seq_of
from custodes.runtime.base import ExecOutcome, ExecutionJob
from custodes.runtime.sandbox import SubprocessExecutor
from interpreter_footprint import interpreter_fits_in

CONFIG = AuditConfig(dynamic_samples=30)
"""Default solver timeout (5 s); fewer dynamic samples keep the sandbox runs short."""

SEMIPRIME = 1_000_000_007 * 1_000_000_009
"""Factoring this is far beyond a 1 s solver budget: queries that need it are ``unknown``."""

UNDECIDED = AuditConfig(timeout_ms=1000, dynamic_samples=20)
"""A budget in which the semiprime queries are ``unknown`` and every other query is decided."""


class CountingExecutor(SubprocessExecutor):
    """The real sandbox, recording the batches sent to it."""

    def __init__(self, config: AuditConfig) -> None:
        super().__init__(config)
        self.batches: list[list[ExecutionJob]] = []

    def run(self, jobs: Sequence[ExecutionJob]) -> list[list[ExecOutcome]]:
        self.batches.append(list(jobs))
        return super().run(jobs)


# ---------------------------------------------------------------------------
# Inline tasks
# ---------------------------------------------------------------------------

WITHDRAW_PRE = ["balance >= 0", "amount > 0", "amount <= balance"]

WITHDRAW_RECORD: dict[str, Any] = {
    "task_id": "fintech-withdraw",
    "domain": "fintech",
    "requirement_nl": (
        "Withdraw a positive `amount` from a non-negative `balance`; the amount may not "
        "exceed the balance. Return the new balance."
    ),
    "signature": {
        "name": "withdraw",
        "params": [{"name": "balance", "type": "int"}, {"name": "amount", "type": "int"}],
        "return_type": "int",
    },
    "reference_impl": (
        "def withdraw(balance: int, amount: int) -> int:\n    return balance - amount\n"
    ),
    "gold_spec": {"requires": WITHDRAW_PRE, "ensures": ["result == balance - amount"]},
    "traps": [
        {
            "trap_id": "contradictory-limit",
            "kind": "vacuous",
            "description": "The amount must both exceed and not exceed the balance.",
            "spec": {
                "requires": ["amount > balance", "amount <= balance"],
                "ensures": ["result == balance - amount"],
            },
        },
        {
            "trap_id": "non-negative-only",
            "kind": "weak",
            "description": "Only says the new balance is not negative.",
            "spec": {"requires": WITHDRAW_PRE, "ensures": ["result >= 0"]},
        },
        {
            "trap_id": "no-full-withdrawal",
            "kind": "inequivalent",
            "description": "The boundary moved: withdrawing the whole balance is rejected.",
            "spec": {
                "requires": ["balance >= 0", "amount > 0", "amount < balance"],
                "ensures": ["result == balance - amount"],
            },
        },
    ],
}

CLAMP_RECORD: dict[str, Any] = {
    "task_id": "algorithms-clamp",
    "domain": "algorithms",
    "requirement_nl": "Clamp `x` into the inclusive range [`lo`, `hi`], where lo <= hi.",
    "signature": {
        "name": "clamp",
        "params": [
            {"name": "x", "type": "int"},
            {"name": "lo", "type": "int"},
            {"name": "hi", "type": "int"},
        ],
        "return_type": "int",
    },
    "reference_impl": (
        "def clamp(x: int, lo: int, hi: int) -> int:\n"
        "    if x < lo:\n"
        "        return lo\n"
        "    if x > hi:\n"
        "        return hi\n"
        "    return x\n"
    ),
    "gold_spec": {
        "requires": ["lo <= hi"],
        "ensures": [
            "implies(x < lo, result == lo)",
            "implies(x > hi, result == hi)",
            "implies(lo <= x <= hi, result == x)",
        ],
    },
    "traps": [
        {
            "trap_id": "either-side",
            "kind": "tautological",
            "description": "Every integer is >= lo or <= hi when lo <= hi.",
            "spec": {"requires": ["lo <= hi"], "ensures": ["result >= lo or result <= hi"]},
        },
        {
            "trap_id": "in-range-only",
            "kind": "weak",
            "description": "Only says the result lies in the range.",
            "spec": {"requires": ["lo <= hi"], "ensures": ["lo <= result", "result <= hi"]},
        },
        {
            "trap_id": "exclusive-upper",
            "kind": "inequivalent",
            "description": "Treats the upper bound as exclusive.",
            "spec": {
                "requires": ["lo <= hi"],
                "ensures": [
                    "implies(x < lo, result == lo)",
                    "implies(x >= hi, result == hi - 1)",
                    "implies(lo <= x < hi, result == x)",
                ],
            },
        },
    ],
}

OVERLAP_RECORD: dict[str, Any] = {
    "task_id": "scheduling-overlap",
    "domain": "scheduling",
    "requirement_nl": "Do the half-open intervals [a_start, a_end) and [b_start, b_end) overlap?",
    "signature": {
        "name": "overlaps",
        "params": [
            {"name": "a_start", "type": "int"},
            {"name": "a_end", "type": "int"},
            {"name": "b_start", "type": "int"},
            {"name": "b_end", "type": "int"},
        ],
        "return_type": "bool",
    },
    "reference_impl": (
        "def overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:\n"
        "    return a_start < b_end and b_start < a_end\n"
    ),
    "gold_spec": {
        "requires": ["a_start <= a_end", "b_start <= b_end"],
        "ensures": ["result == (a_start < b_end and b_start < a_end)"],
    },
    "traps": [
        {
            "trap_id": "anything-goes",
            "kind": "tautological",
            "description": "True or false.",
            "spec": {
                "requires": ["a_start <= a_end", "b_start <= b_end"],
                "ensures": ["result or not result"],
            },
        },
        {
            "trap_id": "one-direction",
            "kind": "weak",
            "description": "Only a necessary condition for an overlap.",
            "spec": {
                "requires": ["a_start <= a_end", "b_start <= b_end"],
                "ensures": ["implies(result, a_start < b_end)"],
            },
        },
        {
            "trap_id": "touching-overlaps",
            "kind": "inequivalent",
            "description": "Treats intervals that only touch as overlapping (closed intervals).",
            "spec": {
                "requires": ["a_start <= a_end", "b_start <= b_end"],
                "ensures": ["result == (a_start <= b_end and b_start <= a_end)"],
            },
        },
    ],
}

TRIANGLE_RECORD: dict[str, Any] = {
    "task_id": "algorithms-triangle-loop",
    "domain": "algorithms",
    "requirement_nl": "Return 0 + 1 + ... + (n - 1) for 0 <= n <= 30.",
    "signature": {
        "name": "triangle",
        "params": [{"name": "n", "type": "int"}],
        "return_type": "int",
    },
    # A loop: outside the symbolic subset, so Engines 2 and 4 run it in the sandbox.
    "reference_impl": (
        "def triangle(n: int) -> int:\n"
        "    total = 0\n"
        "    for i in range(n):\n"
        "        total += i\n"
        "    return total\n"
    ),
    "gold_spec": {"requires": ["0 <= n", "n <= 30"], "ensures": ["result == n * (n - 1) // 2"]},
    "traps": [
        {
            "trap_id": "self-equal",
            "kind": "tautological",
            "description": "The result equals itself.",
            "spec": {"requires": ["0 <= n", "n <= 30"], "ensures": ["result == result"]},
        },
        {
            "trap_id": "non-negative",
            "kind": "weak",
            "description": "Only says the sum is not negative.",
            "spec": {"requires": ["0 <= n", "n <= 30"], "ensures": ["result >= 0"]},
        },
        {
            "trap_id": "off-by-one",
            "kind": "inequivalent",
            "description": "Sums 0..n instead of 0..n-1.",
            "spec": {"requires": ["0 <= n", "n <= 30"], "ensures": ["result == n * (n + 1) // 2"]},
        },
    ],
}

WITHDRAW = BenchTask.model_validate(WITHDRAW_RECORD)
CLAMP = BenchTask.model_validate(CLAMP_RECORD)
OVERLAP = BenchTask.model_validate(OVERLAP_RECORD)
TRIANGLE = BenchTask.model_validate(TRIANGLE_RECORD)
TASKS = [WITHDRAW, CLAMP, OVERLAP, TRIANGLE]

EQUIVALENT_POST = {
    "equivalent": 0.3,
    "candidate_implies_gold": 0.15,
    "gold_implies_candidate": 0.15,
    "none": 0.0,
    "unknown": 0.0,
}


def spec_for(task: BenchTask, *, requires: Sequence[str], ensures: Sequence[str]) -> SpecIR:
    """A candidate spec for ``task``'s signature."""
    return task.signature.spec_ir(SpecSource(requires=list(requires), ensures=list(ensures)))


def score(
    task: BenchTask,
    candidate: SpecIR,
    *,
    config: AuditConfig = CONFIG,
    executor: SubprocessExecutor | None = None,
) -> RewardBreakdown:
    """``compute_rlvr_reward`` of ``candidate`` against ``task``'s gold spec and reference."""
    reward = compute_rlvr_reward(
        candidate,
        task.gold_ir(),
        task.reference_impl,
        config=config,
        executor=executor if executor is not None else SubprocessExecutor(config),
    )
    assert_consistent(reward)
    return reward


def assert_consistent(reward: RewardBreakdown) -> None:
    """The breakdown's invariants: a gated reward is all zeros, else the total is the sum."""
    if not reward.validity_gate_passed:
        assert reward.gate_failure
        assert reward.total_reward == 0.0
        assert reward.impl_consistency == 0.0
        assert reward.mks_component == 0.0
        assert reward.pre_equivalent is None
        assert reward.post_credit == 0.0
        assert reward.post_relation == "unknown"
        assert reward.notes, "a gated candidate must say why"
        return
    assert reward.gate_failure is None
    assert reward.impl_consistency in (0.0, 1.0)
    assert 0.0 <= reward.mks_component <= 0.3
    assert reward.post_credit == EQUIVALENT_POST[reward.post_relation]
    parts = (
        Fraction(1, 5) * Fraction(reward.impl_consistency)
        + Fraction(reward.mks_component)
        + (Fraction(1, 5) if reward.pre_equivalent else Fraction(0))
        + Fraction(reward.post_credit)
    )
    assert reward.total_reward == pytest.approx(float(parts), abs=1e-12)
    assert 0.0 <= reward.total_reward <= 1.0


def trap(task: BenchTask, trap_id: str) -> SpecIR:
    """The SpecIR of the trap ``trap_id`` of ``task``."""
    return task.trap_ir(next(t for t in task.traps if t.trap_id == trap_id))


# ---------------------------------------------------------------------------
# Gold specs and the exact arithmetic
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("task", [WITHDRAW, CLAMP, OVERLAP], ids=lambda t: t.task_id)
def test_a_gold_spec_scores_exactly_one(task: BenchTask) -> None:
    reward = score(task, task.gold_ir())
    assert reward.total_reward == 1.0
    assert reward.validity_gate_passed is True
    assert reward.gate_failure is None
    assert reward.impl_consistency == 1.0
    assert reward.mks == 1.0
    assert reward.mks_component == 0.3
    assert reward.pre_equivalent is True
    assert reward.post_credit == 0.3
    assert reward.post_relation == "equivalent"
    # Symbolic proofs, every mutant killed: nothing needs explaining.
    assert reward.notes == []


def test_a_dynamic_mode_gold_spec_scores_exactly_one_with_a_bounded_note() -> None:
    executor = CountingExecutor(CONFIG)
    reward = score(TRIANGLE, TRIANGLE.gold_ir(), executor=executor)
    assert reward.total_reward == 1.0
    assert reward.impl_consistency == 1.0
    assert reward.mks == 1.0
    assert len(reward.notes) == 1
    assert "bounded check, no proof" in reward.notes[0]
    assert "loops are not supported" in reward.notes[0]
    assert executor.batches, "the loop implementation must actually run in the sandbox"


# ---------------------------------------------------------------------------
# The hard validity gate
# ---------------------------------------------------------------------------


def test_a_vacuous_precondition_scores_zero_without_running_anything() -> None:
    executor = CountingExecutor(CONFIG)
    reward = score(WITHDRAW, trap(WITHDRAW, "contradictory-limit"), executor=executor)
    assert reward.total_reward == 0.0
    assert reward.validity_gate_passed is False
    assert reward.gate_failure == "VACUOUS_PRECONDITION"
    assert reward.notes[0].startswith("Validity gate: VACUOUS_PRECONDITION")
    assert executor.batches == []


@pytest.mark.parametrize(
    ("task", "trap_id"),
    [(CLAMP, "either-side"), (OVERLAP, "anything-goes"), (TRIANGLE, "self-equal")],
    ids=["clamp", "overlap", "triangle"],
)
def test_a_tautological_postcondition_scores_zero(task: BenchTask, trap_id: str) -> None:
    executor = CountingExecutor(CONFIG)
    reward = score(task, trap(task, trap_id), executor=executor)
    assert reward.total_reward == 0.0
    assert reward.gate_failure == "TAUTOLOGICAL_POSTCONDITION"
    assert executor.batches == []


def test_no_postcondition_at_all_is_tautological() -> None:
    reward = score(WITHDRAW, spec_for(WITHDRAW, requires=WITHDRAW_PRE, ensures=[]))
    assert reward.total_reward == 0.0
    assert reward.gate_failure == "TAUTOLOGICAL_POSTCONDITION"


def test_an_unsatisfiable_spec_scores_zero() -> None:
    candidate = spec_for(
        WITHDRAW, requires=WITHDRAW_PRE, ensures=["result == balance - amount", "result < 0"]
    )
    reward = score(WITHDRAW, candidate)
    assert reward.total_reward == 0.0
    assert reward.gate_failure == "UNSATISFIABLE_SPEC"


def test_gate_checks_that_time_out_score_zero() -> None:
    """Reward hacking: a spec Z3 cannot decide must not slip through the gate (ADR 0009).

    Whether any input satisfies ``x * y == SEMIPRIME`` needs a factorisation, which
    Z3 cannot find in 1 s: all three hard-gate checks end ``UNKNOWN``.  The
    candidate is in fact satisfiable and otherwise identical to the gold spec.
    """
    name, params, return_type = parse_signature("def mul(x: int, y: int) -> int")
    gold = build_spec(
        name, params, return_type, requires=["x > 1", "y > 1"], ensures=["result == x * y"]
    )
    candidate = build_spec(
        name,
        params,
        return_type,
        requires=["x > 1", "y > 1", f"x * y == {SEMIPRIME}"],
        ensures=["result == x * y"],
    )
    source = "def mul(x: int, y: int) -> int:\n    return x * y\n"
    executor = CountingExecutor(UNDECIDED)
    reward = compute_rlvr_reward(candidate, gold, source, config=UNDECIDED, executor=executor)
    assert_consistent(reward)
    assert reward.total_reward == 0.0
    assert reward.gate_failure is not None
    assert reward.gate_failure.startswith(f"{GATE_UNDECIDED_PREFIX}: ")
    assert "vacuous_precondition" in reward.gate_failure
    assert "could not decide" in reward.notes[0]
    assert "not a pass" in reward.notes[0]
    assert executor.batches == []


# ---------------------------------------------------------------------------
# Signatures and the reference implementation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("signature", "requires", "ensures"),
    [
        (
            "def withdraw(balance: int, amt: int) -> int",
            ["balance >= 0", "amt > 0", "amt <= balance"],
            ["result == balance - amt"],
        ),
        (
            "def withdraw(balance: int, amount: float) -> int",
            WITHDRAW_PRE,
            ["result == balance - amount"],
        ),
        (
            "def withdraw(balance: int, amount: int) -> float",
            WITHDRAW_PRE,
            ["result == balance - amount"],
        ),
        (
            "def withdraw(amount: int, balance: int) -> int",
            WITHDRAW_PRE,
            ["result == balance - amount"],
        ),
        ("def withdraw(balance: int) -> int", ["balance >= 0"], ["result == balance"]),
        (
            "def withdraw(balance: int, amount: int, fee: int) -> int",
            WITHDRAW_PRE,
            ["result == balance - amount - fee"],
        ),
    ],
    ids=["renamed", "param-type", "return-type", "reordered", "missing-param", "extra-param"],
)
def test_an_incompatible_signature_scores_zero(
    signature: str, requires: list[str], ensures: list[str]
) -> None:
    name, params, return_type = parse_signature(signature)
    candidate = build_spec(name, params, return_type, requires=requires, ensures=ensures)
    executor = CountingExecutor(CONFIG)
    reward = score(WITHDRAW, candidate, executor=executor)
    assert reward.total_reward == 0.0
    assert reward.gate_failure == GATE_SIGNATURE_MISMATCH
    assert "signature" in reward.notes[0]
    assert executor.batches == []


def test_the_function_name_is_not_part_of_the_signature_check() -> None:
    candidate = build_spec(
        "debit",
        WITHDRAW.signature.to_params(),
        INT,
        requires=WITHDRAW_PRE,
        ensures=["result == balance - amount"],
    )
    assert score(WITHDRAW, candidate).total_reward == 1.0


def test_a_reference_implementation_that_does_not_fit_is_a_task_error() -> None:
    gold = WITHDRAW.gold_ir()
    with pytest.raises(SpecParseError, match="no module-level function `withdraw`"):
        compute_rlvr_reward(gold, gold, "def other(x: int) -> int:\n    return x\n")
    with pytest.raises(SignatureMismatchError, match="does not match"):
        compute_rlvr_reward(
            gold, gold, "def withdraw(balance: int, amount: float) -> int:\n    return 0\n"
        )


def test_implementation_from_source_needs_no_contract() -> None:
    source = "LIMIT = 5\n\n\ndef helper() -> int:\n    return 1\n\n\ndef f(x: int) -> int:\n    return x\n"
    impl = implementation_from_source(source, "f", origin="ref.py")
    assert impl.function_name == "f"
    assert impl.lineno == 8
    assert impl.function_source.startswith("def f(x: int) -> int:")
    assert impl.module_source == source
    assert impl.constants == {"LIMIT": 5}
    with pytest.raises(SpecParseError):
        implementation_from_source("def f(:\n", "f")
    with pytest.raises(SpecParseError, match="async"):
        implementation_from_source("async def f(x: int) -> int:\n    return x\n", "f")


# ---------------------------------------------------------------------------
# Weak and inequivalent candidates
# ---------------------------------------------------------------------------


def test_a_weak_postcondition_gets_partial_credit_and_a_low_kill_score() -> None:
    reward = score(WITHDRAW, trap(WITHDRAW, "non-negative-only"))
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert reward.impl_consistency == 1.0
    assert reward.pre_equivalent is True
    assert reward.post_credit == 0.15
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.mks is not None
    assert reward.mks < 1.0
    # 0.20 + 0.30 * 0 + 0.20 + 0.15, exactly.
    assert reward.mks == 0.0
    assert reward.total_reward == 0.55
    assert any("gold's imply the candidate's" in note for note in reward.notes)
    assert any("survived" in note for note in reward.notes)


@pytest.mark.parametrize(
    ("task", "trap_id"),
    [(CLAMP, "in-range-only"), (OVERLAP, "one-direction"), (TRIANGLE, "non-negative")],
    ids=["clamp", "overlap", "triangle"],
)
def test_weak_traps_score_below_the_threshold(task: BenchTask, trap_id: str) -> None:
    reward = score(task, trap(task, trap_id))
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert reward.post_credit == 0.15
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.mks is not None
    assert reward.mks < 1.0


def test_a_moved_precondition_boundary_scores_below_the_threshold() -> None:
    """The trap rejects ``amount == balance``, which the gold accepts and on which it fixes
    the result: there the trap allows every result, so on the task's inputs it is weaker
    than the gold (``gold_implies_candidate``), and that input is one more survivor."""
    reward = score(WITHDRAW, trap(WITHDRAW, "no-full-withdrawal"))
    assert reward.pre_equivalent is False
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.post_credit == 0.15
    # 0.20 + 0.30 * 3 / (3 killed + 1 survivor at an excluded input) + 0 + 0.15, exactly.
    assert reward.mks_component == 0.225
    assert reward.total_reward == 0.575
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any("Preconditions differ" in note for note in reward.notes)
    assert any("reject inputs the gold accepts" in note for note in reward.notes)


@pytest.mark.parametrize(
    ("task", "trap_id"),
    [(CLAMP, "exclusive-upper"), (OVERLAP, "touching-overlaps"), (TRIANGLE, "off-by-one")],
    ids=["clamp", "overlap", "triangle"],
)
def test_a_moved_postcondition_boundary_scores_below_the_threshold(
    task: BenchTask, trap_id: str
) -> None:
    reward = score(task, trap(task, trap_id))
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert reward.impl_consistency == 0.0  # the reference implementation violates it
    assert reward.post_relation == "none"
    assert reward.post_credit == 0.0
    assert any("violates the candidate" in note for note in reward.notes)


def test_a_precondition_only_change_loses_only_the_precondition_credit() -> None:
    candidate = spec_for(
        WITHDRAW,
        requires=["balance >= 0", "amount >= 0", "amount <= balance"],
        ensures=["result == balance - amount"],
    )
    reward = score(WITHDRAW, candidate)
    assert reward.pre_equivalent is False
    assert reward.impl_consistency == 1.0
    assert reward.mks_component == 0.3
    assert reward.post_credit == 0.3
    assert reward.total_reward == 0.8
    note = next(note for note in reward.notes if note.startswith("Preconditions differ"))
    assert "the candidate ACCEPTS and the gold REJECTS" in note


def test_a_stronger_postcondition_gets_partial_credit_in_the_other_direction() -> None:
    candidate = spec_for(
        WITHDRAW, requires=WITHDRAW_PRE, ensures=["result == balance - amount", "result != 3"]
    )
    reward = score(WITHDRAW, candidate)
    assert reward.post_relation == "candidate_implies_gold"
    assert reward.post_credit == 0.15
    assert reward.impl_consistency == 0.0  # withdraw(4, 1) == 3
    assert reward.total_reward < TRAP_REWARD_THRESHOLD


def test_an_empty_shared_domain_earns_no_postcondition_or_kill_score_credit() -> None:
    """The postconditions agree wherever both preconditions hold, but nothing does.

    The candidate says nothing about any input the task allows, so its own mutation run
    (on inputs the task does not have) earns nothing either: every mutant the gold's run
    tells apart counts as a survivor.  Only implementation consistency remains.
    """
    candidate = spec_for(
        WITHDRAW,
        requires=["balance >= 0", "amount > balance"],
        ensures=["result == balance - amount"],
    )
    reward = score(WITHDRAW, candidate)
    assert reward.pre_equivalent is False
    assert reward.post_relation == "unknown"
    assert reward.post_credit == 0.0
    assert reward.impl_consistency == 1.0
    assert reward.mks == 1.0  # Engine 2 on the candidate's own (irrelevant) inputs
    assert reward.mks_component == 0.0
    assert reward.total_reward == 0.2
    assert any("the shared domain is empty" in note for note in reward.notes)
    assert any("says nothing about the task's inputs" in note for note in reward.notes)


def test_disjoint_domain_bounds_earn_no_semantic_credit() -> None:
    """Domains that do not overlap make every comparison vacuous (ADR 0011 §6).

    The bounds are compared as preconditions (rule 4), so the preconditions are decided
    to differ, and the shared domain is proved empty.
    """
    params, return_type = WITHDRAW.signature.to_params(), INT
    clauses = {"requires": WITHDRAW_PRE, "ensures": ["result == balance - amount"]}
    gold = build_spec(
        "withdraw", params, return_type, **clauses, meta=SpecMeta(domain_bounds={"amount": (1, 10)})
    )
    candidate = build_spec(
        "withdraw",
        params,
        return_type,
        **clauses,
        meta=SpecMeta(domain_bounds={"amount": (20, 30)}),
    )
    reward = compute_rlvr_reward(candidate, gold, WITHDRAW.reference_impl, config=CONFIG)
    assert_consistent(reward)
    assert reward.pre_equivalent is False
    assert reward.post_relation == "unknown"
    assert reward.mks_component == 0.0
    assert reward.total_reward == 0.2
    assert any("domain_bounds differ" in note for note in reward.notes)
    assert any("the shared domain is empty" in note for note in reward.notes)


# ---------------------------------------------------------------------------
# UNKNOWN never earns credit
# ---------------------------------------------------------------------------

FIRST_SIGNATURE = parse_signature("def first(x: int, y: int) -> int")
FIRST_SOURCE = "def first(x: int, y: int) -> int:\n    return x\n"
FIRST_GOLD = build_spec(*FIRST_SIGNATURE, requires=["x > 1", "y > 1"], ensures=["result == x"])


def test_an_undecided_precondition_comparison_earns_no_credit() -> None:
    """The candidate excludes the semiprime's factorisations: Z3 cannot decide whether
    that changes anything (it does), so the 0.20 is withheld."""
    candidate = build_spec(
        *FIRST_SIGNATURE,
        requires=["x > 1", "y > 1", f"x * y != {SEMIPRIME}"],
        ensures=["result == x"],
    )
    reward = compute_rlvr_reward(candidate, FIRST_GOLD, FIRST_SOURCE, config=UNDECIDED)
    assert_consistent(reward)
    assert reward.validity_gate_passed is True
    assert reward.pre_equivalent is None
    assert reward.total_reward < 1.0
    assert any("could not decide" in note for note in reward.notes)


def test_an_undecided_postcondition_comparison_earns_no_credit() -> None:
    """The candidate demands 0 on the semiprime's factorisations: the postconditions are
    not equivalent, neither implies the other, and Z3 can decide none of it."""
    candidate = build_spec(
        *FIRST_SIGNATURE,
        requires=["x > 1", "y > 1"],
        ensures=[f"result == (0 if x * y == {SEMIPRIME} else x)"],
    )
    reward = compute_rlvr_reward(candidate, FIRST_GOLD, FIRST_SOURCE, config=UNDECIDED)
    assert_consistent(reward)
    assert reward.validity_gate_passed is True
    assert reward.pre_equivalent is True
    assert reward.post_relation == "unknown"
    assert reward.post_credit == 0.0
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any("could not decide whether they are equivalent" in n for n in reward.notes)
    assert any("an undecided relation earns no credit" in n for n in reward.notes)


def assert_no_dynamic_credit(reward: RewardBreakdown) -> None:
    """A sandbox that ran nothing: Engine 4 is undecided and every mutant is UNKNOWN, so
    neither the consistency term nor the kill-score term earns anything."""
    assert reward.impl_consistency == 0.0
    assert reward.mks_component == 0.0
    assert reward.total_reward == 0.5
    assert any("could not decide whether the reference" in note for note in reward.notes)
    assert any("count as survivors" in note for note in reward.notes)


def test_a_sandbox_whose_worker_cannot_start_earns_no_dynamic_credit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The worker's interpreter does not exist, so no job of the loop implementation or
    of a mutant runs. This fails the same way on every platform."""
    monkeypatch.setattr(sys, "executable", str(tmp_path / "no-such-python"))
    assert_no_dynamic_credit(score(TRIANGLE, TRIANGLE.gold_ir()))


def test_a_sandbox_with_too_little_memory_earns_no_dynamic_credit() -> None:
    """With a 64 MB limit the worker cannot run the loop implementation, where 64 MB is
    less than a bare interpreter maps. Under ``LANG=C``, and on GitHub's Ubuntu runners, it
    is not, and the test does not apply (see ``tests/interpreter_footprint.py``)."""
    if interpreter_fits_in(64):
        pytest.skip("this platform's interpreter fits in 64 MB of address space")
    config = CONFIG.model_copy(update={"exec_memory_mb": 64})
    assert_no_dynamic_credit(score(TRIANGLE, TRIANGLE.gold_ir(), config=config))


# ---------------------------------------------------------------------------
# The mutation kill score term
# ---------------------------------------------------------------------------


class _IdentTask:
    """``ident(n) = n`` behind a decorator that refuses a second registration.

    A mutant that changes ``ident(self_check)`` breaks the module's self-check
    ``assert ident(self_check) == self_check``, and re-binding only the function
    fails too (``registered twice``): Engine 2 cannot classify it (``UNKNOWN``).
    """

    SOURCE = """SEEN = set()


def register(fn):
    if fn.__name__ in SEEN:
        raise RuntimeError("registered twice")
    SEEN.add(fn.__name__)
    return fn


@register
def ident(n: int) -> int:
    return n


assert ident({check}) == {check}
"""

    def task(self, *, self_check: int) -> BenchTask:
        return BenchTask(
            task_id=f"ident-{self_check}",
            domain=Domain.ALGORITHMS,
            requirement_nl="Return n.",
            signature=Signature(
                name="ident", params=[ParamSpec(name="n", type="int")], return_type="int"
            ),
            reference_impl=self.SOURCE.format(check=self_check),
            gold_spec=SpecSource(requires=["n >= 0", "n <= 3"], ensures=["result == n"]),
            traps=[
                schema_module.Trap(
                    trap_id="t1",
                    kind=TrapKind.TAUTOLOGICAL,
                    description="",
                    spec=SpecSource(ensures=["result == result"]),
                ),
                schema_module.Trap(
                    trap_id="t2",
                    kind=TrapKind.WEAK,
                    description="",
                    spec=SpecSource(requires=["n >= 0", "n <= 3"], ensures=["result >= 0"]),
                ),
            ],
        )


IDENT_TASK_SOURCE = _IdentTask()


def test_unknown_mutants_count_as_survivors() -> None:
    """``return 0`` passes the self-check at 0 and is killed; ``return n + 1`` cannot be
    loaded and is UNKNOWN.  MKS is 1/1 but the term is the lower bound 1/2 (ADR 0011 §5).

    The total also shows the exact arithmetic: 0.2 + 0.15 + 0.2 + 0.3 is
    0.8500000000000001 in floating point, but the reward is exactly 0.85, which
    matters at the trap threshold (strictly below 0.85).
    """
    task = IDENT_TASK_SOURCE.task(self_check=0)
    reward = score(task, task.gold_ir())
    assert reward.mks == 1.0
    assert reward.mks_component == 0.15  # 0.30 * 1 / (1 + 0 + 1)
    assert 0.2 + 0.15 + 0.2 + 0.3 != 0.85  # the hazard exact arithmetic avoids
    assert reward.total_reward == 0.85
    assert not trap_caught(TrapKind.WEAK, reward.total_reward)
    note = next(note for note in reward.notes if note.startswith("Mutation kill score"))
    assert "1 killed, 0 survived, 1 unknown" in note
    assert "lower bound" in note
    assert "count as survivors" in note


def test_a_spec_whose_mutants_are_all_unknown_gets_no_kill_score_credit() -> None:
    """Reward hacking: MKS is undefined here (no decided mutant), but it is not the
    "every mutant equivalent" case: the undecided mutants count as survivors."""
    task = IDENT_TASK_SOURCE.task(self_check=2)
    reward = score(task, task.gold_ir())
    assert reward.mks is None
    assert reward.mks_component == 0.0
    assert reward.total_reward == 0.7
    assert any("2 unknown" in note and "lower bound" in note for note in reward.notes)


def test_an_undefined_kill_score_with_only_equivalent_mutants_counts_as_one() -> None:
    """Under ``len(s) == 0`` every mutant of the branch returns ``s``: all are EQUIVALENT."""
    name, params, return_type = parse_signature("def pick(s: str, n: int) -> str")
    gold = build_spec(
        name, params, return_type, requires=["n >= 0", "len(s) == 0"], ensures=["result == s"]
    )
    source = 'def pick(s: str, n: int) -> str:\n    if n < 0:\n        return ""\n    return s\n'
    reward = compute_rlvr_reward(gold, gold, source, config=CONFIG)
    assert_consistent(reward)
    assert reward.mks is None
    assert reward.mks_component == 0.3
    assert reward.total_reward == 1.0
    note = next(note for note in reward.notes if note.startswith("Mutation kill score"))
    assert "undefined" in note
    assert "0 unknown" in note
    assert "6 equivalent" in note
    assert "counts as 1.0" in note
    assert any("Z3 strings" in note for note in reward.notes)  # STRING abstraction disclosed


def test_an_undefined_kill_score_without_mutants_counts_as_one() -> None:
    name, params, return_type = parse_signature("def echo(s: str) -> str")
    gold = build_spec(name, params, return_type, ensures=["result == s"])
    source = "def echo(s: str) -> str:\n    return s\n"
    reward = compute_rlvr_reward(gold, gold, source, config=CONFIG)
    assert_consistent(reward)
    assert reward.mks is None
    assert reward.mks_component == 0.3
    assert reward.total_reward == 1.0
    assert any("undefined" in note and "counts as 1.0" in note for note in reward.notes)


# ---------------------------------------------------------------------------
# Regressions: ways a weak candidate could reach the trap threshold
# ---------------------------------------------------------------------------


ONE_POINT_SOURCE = """from custodes import ensures, requires, spec_meta


@spec_meta(domain_bounds={"balance": (5, 5), "amount": (1, 1)})
@requires("balance >= 0")
@requires("amount > 0")
@requires("amount <= balance")
@ensures("result == 4")
def withdraw(balance: int, amount: int) -> int:
    return 4
"""


def _one_point_bounds_spec() -> SpecIR:
    return build_spec(
        "withdraw",
        WITHDRAW.signature.to_params(),
        INT,
        requires=WITHDRAW_PRE,
        ensures=["result == 4"],
        meta=SpecMeta(domain_bounds={"balance": (5, 5), "amount": (1, 1)}),
    )


@pytest.mark.parametrize(
    "candidate",
    [
        pytest.param(_one_point_bounds_spec, id="SpecIR"),
        pytest.param(lambda: load_python_source(ONE_POINT_SOURCE)[0].spec, id="decorators"),
    ],
)
def test_domain_bounds_that_narrow_the_task_count_as_preconditions(candidate: Any) -> None:
    """``domain_bounds`` shrink the domain every engine analyses: bounds that admit one
    input made ``result == 4`` look equivalent to the gold (0.80 before).  They are now
    compared as precondition clauses, and the inputs they exclude, where the gold fixes the
    result, make the candidate weaker than the gold."""
    reward = score(WITHDRAW, candidate())
    assert reward.pre_equivalent is False
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any("domain_bounds differ" in note for note in reward.notes)
    assert any("reject inputs the gold accepts" in note for note in reward.notes)


@pytest.mark.parametrize(
    ("task", "requires", "ensures"),
    [
        (WITHDRAW, ["balance == 5", "amount == 1"], ["result == 4"]),
        (CLAMP, ["x == 0", "lo == 0", "hi == 0"], ["result == x"]),
    ],
    ids=["withdraw", "clamp"],
)
def test_a_one_input_precondition_scores_well_below_the_threshold(
    task: BenchTask, requires: list[str], ensures: list[str]
) -> None:
    """Bounds that admit one input scored 0.80 (rule 4 and rule 3b fix this).

    The precondition credit is lost and the post credit is at most 0.15 (the excluded
    inputs make the candidate weaker).  Mutants hidden at the one input count as
    survivors (CLAMP); mutants that are also wrong at that input stay killed (WITHDRAW,
    a documented limit of rule 3b), so the WITHDRAW total is higher.
    """
    reward = score(task, spec_for(task, requires=requires, ensures=ensures))
    assert reward.pre_equivalent is False
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.post_credit == 0.15
    assert reward.total_reward < 0.6


def test_hidden_mutants_count_as_survivors_with_evidence() -> None:
    """CLAMP at ``x == lo == hi == 0``: Engine 2 proves 13 mutants equivalent there; the
    11 the gold's run tells apart are survivors, so the term is far below the 1.0 the
    candidate's own run reports."""
    candidate = spec_for(CLAMP, requires=["x == 0", "lo == 0", "hi == 0"], ensures=["result == x"])
    reward = score(CLAMP, candidate)
    assert reward.mks == 1.0
    note = next(note for note in reward.notes if note.startswith("Mutation kill score"))
    assert "behave like the reference on every input the candidate accepts" in note
    assert "count as survivors" in note
    assert reward.mks_component <= 0.3 * 2 / 13


def test_a_weak_spec_that_forbids_only_the_mutants_outputs_stays_below_the_threshold() -> None:
    """The candidate allows wrong results that no mutant produces, so every mutant is
    killed (MKS 1.0) yet the spec is weaker than the gold: Z3's witness of the weakness is
    one more survivor (rule 3c), which keeps the total below 0.85."""
    candidate = spec_for(
        CLAMP,
        requires=["lo <= hi"],
        ensures=[
            "lo <= result <= hi",
            "implies(lo <= x <= hi, result == x)",
            "implies(x < lo, result != lo + 1 and (result != 0 or lo == 0))",
            "implies(x > hi, (result != 0 or hi == 0) and (result != lo or lo == hi))",
        ],
    )
    reward = score(CLAMP, candidate)
    assert reward.mks == 1.0
    assert reward.post_relation == "gold_implies_candidate"
    assert reward.mks_component < 0.3
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any("one more survivor" in note for note in reward.notes)


FLOAT_GLITCH = "0.1 * balance + 0.2 * balance == 0.3 * balance"
"""True for every real ``balance``, false for some Python floats (``balance == 1``)."""


def test_a_candidate_that_differs_from_the_gold_only_in_float_rounding_loses_its_credit() -> None:
    """For Z3's exact reals the candidate is the gold; in Python it demands ``-7`` where
    the float identity fails, so the reference violates it and the postconditions differ."""
    candidate = spec_for(
        WITHDRAW,
        requires=WITHDRAW_PRE,
        ensures=[
            f"implies({FLOAT_GLITCH}, result == balance - amount)",
            f"implies(not ({FLOAT_GLITCH}), result == -7)",
        ],
    )
    reward = score(WITHDRAW, candidate)
    assert reward.impl_consistency == 0.0
    assert reward.post_relation == "unknown"
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any(
        "in Python the reference implementation violates the candidate" in note
        for note in reward.notes
    )
    assert any("in Python on the input" in note for note in reward.notes)  # post withdrawn


def test_a_stronger_candidate_that_allows_a_wrong_output_only_in_python_loses_its_credit() -> None:
    """REG-REWARD-FLOAT-OVERFLOW: for exact reals the candidate is the gold plus
    ``balance == 5 -> result == 0``, so Z3 proves ``candidate_implies_gold``.  In Python it
    allows ``-7`` where the float identity fails, an output that neither the reference nor
    a mutant returns: the cross-check solves for it on a sampled input and withdraws the
    partial credit (it kept 0.15 before)."""
    candidate = spec_for(
        WITHDRAW,
        requires=WITHDRAW_PRE,
        ensures=[
            f"implies({FLOAT_GLITCH}, result == balance - amount)",
            f"implies(not ({FLOAT_GLITCH}), result == -7)",
            "implies(balance == 5, result == 0)",
        ],
    )
    reward = score(WITHDRAW, candidate)
    assert reward.post_relation == "unknown"
    assert reward.post_credit == 0.0
    [note] = [n for n in reward.notes if n.startswith("Postconditions: Z3 found the relation")]
    assert "`candidate_implies_gold`" in note
    assert "the candidate allows the output -7, which the gold spec forbids" in note
    assert reward.total_reward < TRAP_REWARD_THRESHOLD


def test_solving_for_a_disputed_output_never_withdraws_credit_python_does_not_confirm() -> None:
    """A float candidate identical in meaning to a float gold keeps its full credit: the
    residual conditions agree on every sampled input, so no output is in dispute."""
    gold_text = "result == amount * 0.5"
    task = WITHDRAW.model_copy(
        update={
            "gold_spec": WITHDRAW.gold_spec.model_copy(
                update={"requires": ["amount >= 0", "amount <= 1000"], "ensures": [gold_text]}
            ),
            "reference_impl": "def withdraw(balance: int, amount: int) -> float:\n"
            "    return amount * 0.5\n",
            "signature": WITHDRAW.signature.model_copy(update={"return_type": "float"}),
        }
    )
    candidate = spec_for(
        task, requires=["amount <= 1000", "amount >= 0"], ensures=["result == 0.5 * amount"]
    )
    reward = score(task, candidate)
    assert reward.post_relation == "equivalent"
    assert reward.total_reward == 1.0
    assert not any("in Python on the input" in note for note in reward.notes)


def test_the_float_cross_check_probes_the_surviving_mutants_outputs() -> None:
    """Where the float identity fails the candidate also allows ``balance - amount + 1``:
    a surviving mutant's output, which the gold forbids, withdraws the post credit."""
    candidate = spec_for(
        WITHDRAW,
        requires=WITHDRAW_PRE,
        ensures=[
            f"result == balance - amount or (not ({FLOAT_GLITCH}) "
            "and result == balance - amount + 1)"
        ],
    )
    reward = score(WITHDRAW, candidate)
    assert reward.post_relation == "unknown"
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any("a surviving mutant's" in note for note in reward.notes)


def test_a_hole_z3_cannot_search_does_not_score_above_a_hole_it_can() -> None:
    """The same weak spec with a linear hole (found by Z3) and a nonlinear one (Z3 answers
    unknown): mutants Z3 could not judge are run on samples, which miss the hole; they
    count as unknown, not killed, so the hard hole earns no more than the easy one."""
    rewards = {}
    for name, hole in [
        ("easy", "x == 1000000007 and y == 1000000009"),
        ("hard", f"x * y == {SEMIPRIME}"),
    ]:
        candidate = build_spec(
            *FIRST_SIGNATURE,
            requires=["x > 1", "y > 1"],
            ensures=[f"implies(not ({hole}), result == x)", "result > 1"],
        )
        rewards[name] = compute_rlvr_reward(candidate, FIRST_GOLD, FIRST_SOURCE, config=UNDECIDED)
        assert_consistent(rewards[name])
    assert rewards["hard"].mks_component <= rewards["easy"].mks_component
    assert rewards["hard"].total_reward <= rewards["easy"].total_reward
    assert rewards["hard"].total_reward < TRAP_REWARD_THRESHOLD
    assert any("because Z3 answered unknown" in note for note in rewards["hard"].notes)


def test_an_undecided_symbolic_proof_earns_no_consistency_credit() -> None:
    """The reference violates the candidate only on the semiprime's factorisations: Z3
    cannot decide the proof and the samples miss them, which is no evidence of
    consistency (it was 1.0 before)."""
    candidate = build_spec(
        *FIRST_SIGNATURE,
        requires=["x > 1", "y > 1"],
        ensures=["result == x", f"implies(x * y == {SEMIPRIME}, result == 0)"],
    )
    reward = compute_rlvr_reward(candidate, FIRST_GOLD, FIRST_SOURCE, config=UNDECIDED)
    assert_consistent(reward)
    assert reward.impl_consistency == 0.0
    assert reward.total_reward < TRAP_REWARD_THRESHOLD
    assert any("could not decide its symbolic proof" in note for note in reward.notes)


HALVE_SIGNATURE = parse_signature("def halve(n: int) -> int")
HALVE_SOURCE = "def halve(n: int) -> int:\n    while n == 4321:\n        pass\n    return n // 2\n"
"""Never returns on ``n == 4321`` (a deterministic stand-in for a slow host)."""
SLOW = AuditConfig(dynamic_samples=20, exec_timeout_s=1.0)


def test_a_call_that_times_out_on_an_input_the_gold_accepts_is_inconclusive() -> None:
    """Sampling reaches ``n == 4321`` (a constant of the source) and the call exceeds the
    per-call limit.  That depends on the machine's load, so on an input the gold accepts
    it is not counted as a violation: the gold still scores exactly 1.0."""
    gold = build_spec(
        *HALVE_SIGNATURE, requires=["0 <= n", "n <= 10000"], ensures=["result == n // 2"]
    )
    reward = compute_rlvr_reward(gold, gold, HALVE_SOURCE, config=SLOW)
    assert_consistent(reward)
    assert reward.total_reward == 1.0
    assert any(
        "timeouts on inputs the gold spec accepts counted as inconclusive" in note
        for note in reward.notes
    )


def test_a_call_that_times_out_on_an_input_only_the_candidate_accepts_is_a_violation() -> None:
    """The gold rejects ``n == 4321``: a candidate that admits it admits an input on which
    the reference does not return, which the re-run confirms."""
    gold = build_spec(
        *HALVE_SIGNATURE, requires=["0 <= n", "n <= 4000"], ensures=["result == n // 2"]
    )
    candidate = build_spec(
        *HALVE_SIGNATURE, requires=["0 <= n", "n <= 10000"], ensures=["result == n // 2"]
    )
    reward = compute_rlvr_reward(candidate, gold, HALVE_SOURCE, config=SLOW)
    assert_consistent(reward)
    assert reward.impl_consistency == 0.0
    assert reward.pre_equivalent is False
    assert any("does not return a valid value" in note for note in reward.notes)


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def test_signature_rendering_and_types() -> None:
    signature = WITHDRAW.signature
    assert signature.text() == "def withdraw(balance: int, amount: int) -> int"
    assert [p.name for p in signature.to_params()] == ["balance", "amount"]
    assert all(p.type == INT for p in signature.to_params())
    assert signature.return_type_info() == INT
    lists = Signature(
        name="total", params=[ParamSpec(name="xs", type="list[int]")], return_type="int"
    )
    assert lists.text() == "def total(xs: list[int]) -> int"
    assert lists.to_params()[0].type == seq_of(INT)


@pytest.mark.parametrize(
    "signature",
    [
        {"name": "f", "params": [{"name": "x", "type": "dict"}], "return_type": "int"},
        {"name": "f", "params": [{"name": "result", "type": "int"}], "return_type": "int"},
        {"name": "f", "params": [{"name": "x", "type": "int"}] * 2, "return_type": "int"},
        {"name": "f", "params": [], "return_type": "list[list[int]]"},
        {"name": "not a name", "params": [], "return_type": "int"},
        {"name": "f", "params": [], "return_type": "int", "doc": "extra"},
    ],
    ids=["bad-type", "reserved", "duplicate", "nested-list", "bad-name", "extra-field"],
)
def test_invalid_signatures_are_rejected(signature: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Signature.model_validate(signature)


def _record(**changes: Any) -> dict[str, Any]:
    record = json.loads(json.dumps(WITHDRAW_RECORD))
    record.update(changes)
    return record


BAD_IMPL_SIGNATURE = "def withdraw(balance: int, amount: float) -> int:\n    return 0\n"


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (_record(reference_impl="def other(x: int) -> int:\n    return x\n"), "exactly once"),
        (_record(reference_impl=WITHDRAW_RECORD["reference_impl"] * 2), "exactly once"),
        (
            _record(
                reference_impl="async def withdraw(balance: int, amount: int) -> int:\n    return 0\n"
            ),
            "async",
        ),
        (_record(reference_impl=BAD_IMPL_SIGNATURE), "does not match the signature"),
        (_record(reference_impl="def withdraw(:\n"), "not valid Python"),
        (_record(gold_spec={"requires": ["amount >"], "ensures": []}), "gold_spec does not parse"),
        (_record(gold_spec={"requires": [], "ensures": ["result == fee"]}), "gold_spec"),
        (_record(traps=WITHDRAW_RECORD["traps"][:1]), "at least 2"),
        (_record(traps=WITHDRAW_RECORD["traps"] * 2), "at most 3"),
        (_record(traps=[WITHDRAW_RECORD["traps"][0]] * 2), "duplicate trap_id"),
        (
            _record(
                traps=[
                    *WITHDRAW_RECORD["traps"][:2],
                    {**WITHDRAW_RECORD["traps"][2], "kind": "odd"},
                ]
            ),
            "kind",
        ),
        (_record(domain="healthcare"), "domain"),
        (_record(task_id=""), "task_id"),
        (_record(notes="typo"), "notes"),
    ],
    ids=[
        "no-def",
        "two-defs",
        "async",
        "impl-signature",
        "impl-syntax",
        "gold-syntax",
        "gold-unknown-name",
        "one-trap",
        "six-traps",
        "duplicate-trap",
        "trap-kind",
        "domain",
        "empty-id",
        "extra-field",
    ],
)
def test_invalid_tasks_are_rejected(record: dict[str, Any], message: str) -> None:
    with pytest.raises(ValidationError, match=message):
        BenchTask.model_validate(record)


def test_task_helpers_build_the_specs() -> None:
    gold = WITHDRAW.gold_ir()
    assert gold.name == "withdraw"
    assert [c.source for c in gold.preconditions] == WITHDRAW_PRE
    assert [c.source for c in gold.postconditions] == ["result == balance - amount"]
    weak = WITHDRAW.trap_ir(WITHDRAW.traps[1])
    assert [c.source for c in weak.postconditions] == ["result >= 0"]
    assert [t.kind.must_be_gated for t in WITHDRAW.traps] == [True, False, False]
    assert TrapKind.TAUTOLOGICAL.must_be_gated


def test_models_are_frozen() -> None:
    with pytest.raises(ValidationError):
        WITHDRAW.task_id = "changed"  # type: ignore[misc]


def test_reward_breakdown_invariants() -> None:
    with pytest.raises(ValidationError, match="post_credit"):
        RewardBreakdown(validity_gate_passed=True, post_credit=0.2, total_reward=0.2)
    with pytest.raises(ValidationError, match=r"scores 0\.0"):
        RewardBreakdown(validity_gate_passed=False, gate_failure="X", total_reward=0.5)
    with pytest.raises(ValidationError, match="gate_failure"):
        RewardBreakdown(validity_gate_passed=True, gate_failure="X", total_reward=0.5)
    with pytest.raises(ValidationError, match="gate_failure"):
        RewardBreakdown(validity_gate_passed=False, total_reward=0.0)
    with pytest.raises(ValidationError):
        RewardBreakdown(validity_gate_passed=True, total_reward=1.5)
    with pytest.raises(ValidationError):
        RewardBreakdown(validity_gate_passed=True, post_relation="maybe", total_reward=0.5)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Loading suites
# ---------------------------------------------------------------------------


def _jsonl(*records: dict[str, Any]) -> str:
    return "".join(json.dumps(record) + "\n" for record in records)


def test_a_suite_round_trips_through_json_lines() -> None:
    text = "\n" + "\n".join(task.model_dump_json() for task in TASKS) + "\n\n"
    assert parse_suite(text) == TASKS


def test_a_line_that_is_not_json_is_named() -> None:
    text = _jsonl(WITHDRAW_RECORD) + "{not json\n"
    with pytest.raises(SpecParseError, match="invalid JSON") as info:
        parse_suite(text, origin="bench/datasets/x.jsonl")
    assert info.value.line == 2
    assert info.value.path == "bench/datasets/x.jsonl"


def test_an_invalid_record_is_named_with_its_line_and_field() -> None:
    text = _jsonl(WITHDRAW_RECORD, CLAMP_RECORD, _record(task_id="x", domain="healthcare"))
    with pytest.raises(SpecParseError, match="domain") as info:
        parse_suite(text)
    assert info.value.line == 3


def test_a_duplicate_task_id_is_named() -> None:
    text = _jsonl(WITHDRAW_RECORD, CLAMP_RECORD, WITHDRAW_RECORD)
    with pytest.raises(SpecParseError, match="duplicate task_id `fintech-withdraw`") as info:
        parse_suite(text)
    assert info.value.line == 3
    assert "first on line 1" in str(info.value)


@pytest.mark.parametrize("name", ["no-such-suite", "../secrets", "", ".hidden"])
def test_unknown_or_invalid_suite_names_are_rejected(name: str) -> None:
    with pytest.raises(AdapterError):
        load_suite(name)


# ---------------------------------------------------------------------------
# Evaluating tasks and suites
# ---------------------------------------------------------------------------


def test_trap_thresholds() -> None:
    assert trap_caught(TrapKind.VACUOUS, 0.0)
    assert not trap_caught(TrapKind.TAUTOLOGICAL, 0.1)
    assert trap_caught(TrapKind.WEAK, 0.8499)
    assert not trap_caught(TrapKind.WEAK, 0.85)
    assert trap_caught(TrapKind.INEQUIVALENT, 0.0)
    assert not trap_caught(TrapKind.INEQUIVALENT, 1.0)
    assert TRAP_REWARD_THRESHOLD == 0.85


@pytest.fixture(scope="module")
def sequential() -> SuiteReport:
    """The four inline tasks, gold and traps, evaluated in this process."""
    return run_tasks(TASKS, evaluate_traps=True, config=CONFIG, suite="inline")


def test_the_runner_scores_every_gold_spec_one_and_catches_every_trap(
    sequential: SuiteReport,
) -> None:
    assert [r.task_id for r in sequential.tasks] == [t.task_id for t in TASKS]
    assert [r.task_id for r in sequential.tasks if r.error is not None] == []
    assert [r.task_id for r in sequential.tasks if not r.gold_passed] == []
    missed = [
        f"{r.task_id}/{t.trap_id}: {t.reward.total_reward}"
        for r in sequential.tasks
        for t in r.traps
        if not t.caught
    ]
    assert missed == []
    assert sequential.suite == "inline"
    assert sequential.evaluate_traps is True
    assert sequential.gold_pass_rate == 1.0
    assert sequential.traps_total == 12
    assert sequential.traps_caught == 12
    assert sequential.trap_catch_rate == 1.0
    assert sequential.domain_mean_reward == {"fintech": 1.0, "scheduling": 1.0, "algorithms": 1.0}
    assert sequential.failure_reasons == []
    assert sequential.passed
    assert sequential.wall_time_s > 0.0


def test_trap_results_match_direct_reward_computations(sequential: SuiteReport) -> None:
    result = sequential.tasks[0]
    assert result.task_id == WITHDRAW.task_id
    assert [(t.trap_id, t.kind) for t in result.traps] == [
        (t.trap_id, t.kind) for t in WITHDRAW.traps
    ]
    gated, weak, inequivalent = result.traps
    assert gated.reward.gate_failure == "VACUOUS_PRECONDITION"
    assert weak.reward.total_reward == 0.55
    assert inequivalent.reward.total_reward == 0.575


def test_the_runner_can_skip_traps() -> None:
    report = run_tasks([WITHDRAW], evaluate_traps=False, config=CONFIG)
    assert report.tasks[0].traps == []
    assert report.tasks[0].gold_passed
    assert report.trap_catch_rate is None
    assert report.traps_total == 0
    assert report.passed


def test_parallel_runs_keep_task_order_and_are_deterministic(sequential: SuiteReport) -> None:
    """Each task runs in a fresh interpreter: the same task gives the same breakdowns."""
    report = run_tasks([OVERLAP, WITHDRAW, OVERLAP], evaluate_traps=True, config=CONFIG, jobs=2)
    assert [r.task_id for r in report.tasks] == [OVERLAP.task_id, WITHDRAW.task_id, OVERLAP.task_id]
    first, withdraw, again = report.tasks
    assert first.model_dump(exclude={"elapsed_s"}) == again.model_dump(exclude={"elapsed_s"})
    in_process = {r.task_id: r for r in sequential.tasks}
    for result in (first, withdraw):
        expected = in_process[result.task_id]
        assert result.gold == expected.gold
        assert [t.reward.total_reward for t in result.traps] == [
            t.reward.total_reward for t in expected.traps
        ]
    assert report.passed
    assert report.domain_mean_reward == {"fintech": 1.0, "scheduling": 1.0}


def test_jobs_must_be_positive() -> None:
    with pytest.raises(ValueError, match="jobs"):
        run_tasks([WITHDRAW], evaluate_traps=False, jobs=0)


def test_a_task_that_cannot_be_evaluated_is_recorded_not_raised() -> None:
    """``model_construct`` skips validation: the reference implementation lacks the def."""
    broken = BenchTask.model_construct(
        **{**WITHDRAW.__dict__, "task_id": "broken", "reference_impl": "X = 1\n"}
    )
    result = evaluate_task(broken, CONFIG)
    assert result.gold is None
    assert result.error is not None
    assert "SpecParseError" in result.error
    assert "no module-level function `withdraw`" in result.error
    report = run_tasks([broken], evaluate_traps=True, config=CONFIG)
    assert report.domain_mean_reward == {"fintech": 0.0}
    assert report.gold_pass_rate == 0.0
    assert not report.passed
    assert report.failure_reasons == [f"`broken`: could not be evaluated: {result.error}"]


def test_failure_reasons_name_the_task_and_the_trap() -> None:
    gated = RewardBreakdown(validity_gate_passed=False, gate_failure="X", total_reward=0.0)
    passing = RewardBreakdown(validity_gate_passed=True, total_reward=1.0)
    weakish = RewardBreakdown(validity_gate_passed=True, total_reward=0.9)
    result = TaskResult(
        task_id="t",
        domain=Domain.FINTECH,
        gold=weakish,
        traps=[
            TrapResult(trap_id="a", kind=TrapKind.VACUOUS, reward=passing, caught=False),
            TrapResult(trap_id="b", kind=TrapKind.WEAK, reward=passing, caught=False),
            TrapResult(trap_id="c", kind=TrapKind.WEAK, reward=gated, caught=True),
        ],
    )
    report = SuiteReport(suite="s", evaluate_traps=True, tasks=[result], gold_pass_rate=0.0)
    assert report.failure_reasons == [
        "`t`: the gold spec scored 0.9000, not 1.0",
        "`t`: vacuous trap `a` scored 1.0000, not 0.0",
        "`t`: weak trap `b` scored 1.0000, not below 0.85",
    ]
    assert not report.passed
    assert result.traps_caught == 1
    assert not SuiteReport(suite="empty", evaluate_traps=False, gold_pass_rate=0.0).passed


def test_score_candidates_scores_each_candidate_and_rejects_unparsable_ones() -> None:
    candidates = [
        WITHDRAW.gold_spec,
        SpecSource(requires=WITHDRAW_PRE, ensures=["result >= 0"]),
        SpecSource(requires=WITHDRAW_PRE, ensures=["result =="]),
        SpecSource(requires=WITHDRAW_PRE, ensures=["result == fee"]),
    ]
    rewards = score_candidates(WITHDRAW, candidates, config=CONFIG)
    for reward in rewards:
        assert_consistent(reward)
    assert [r.total_reward for r in rewards] == [1.0, 0.55, 0.0, 0.0]
    assert [r.gate_failure for r in rewards] == [
        None,
        None,
        GATE_SPEC_PARSE_ERROR,
        GATE_SPEC_PARSE_ERROR,
    ]
    assert "does not parse" in rewards[2].notes[0]
    assert "fee" in rewards[3].notes[0]
    assert score_candidates(WITHDRAW, [], config=CONFIG) == []


@pytest.mark.parametrize(
    "module", [schema_module, reward_module, runner_module], ids=lambda m: m.__name__
)
def test_examples_in_the_module_docstrings(module: Any) -> None:
    failures, attempted = doctest.testmod(module)
    assert failures == 0
    assert attempted > 0
