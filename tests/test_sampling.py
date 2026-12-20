"""Tests for :mod:`custodes.engines.sampling` (ARCHITECTURE.md §4.6).

Every sample is produced by real Z3 queries, the seeded random generator and the
concrete evaluator; nothing is mocked.  The central property is checked for
every spec here: each returned input satisfies the domain bounds and every
precondition when evaluated concretely (:func:`custodes.ir.evaluator.all_hold`),
has the declared parameter types, and appears once.

Further properties:

* boundary atoms of the preconditions and of the implementation's branch tests
  are hit (``lhs - rhs`` in ``{0, 1, -1}``), which is what kills ``<``/``<=``
  mutants;
* ``count`` is respected and the output is deterministic (also inside a
  Hypothesis test, in a fresh process, and after importing an unrelated module),
  and ``random_seed`` drives the random source;
* narrow preconditions return exactly their solutions, unsatisfiable ones
  return ``[]``; resource limits and unrepresentable models are skipped;
* ``str``/``list``/``bool``/``float`` parameters and SMT-LIB preconditions;
* preconditions Z3 answers ``unknown`` for are sampled via the bounded retry,
  and one that times out costs one timeout, not one per sample;
* ``list[str]`` inputs are enumerated without Z3 timeouts (element-wise
  blocking clauses);
* 200 samples of a three-``int`` spec take a few seconds.

Some tests were checked to fail when the feature they cover is disabled
(boundary atoms, element-wise blocking, the bounded-only mode).
"""

from __future__ import annotations

import ast
import json
import math
import subprocess
import sys
import textwrap
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from custodes.adapters.base import load_path
from custodes.config import AuditConfig
from custodes.engines.sampling import sample_inputs
from custodes.ir.evaluator import all_hold
from custodes.ir.parser import build_spec
from custodes.ir.schema import (
    BOOL,
    INT,
    REAL,
    STR,
    Clause,
    ClauseKind,
    ClauseLanguage,
    Param,
    SpecIR,
    SpecMeta,
    TypeInfo,
    TypeKind,
    seq_of,
)

CONFIG = AuditConfig()
PRINTABLE = {chr(c) for c in range(0x20, 0x7F)}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def params(**types: TypeInfo) -> list[Param]:
    return [Param(name=name, type=t) for name, t in types.items()]


def spec_of(
    types: Mapping[str, TypeInfo],
    requires: Sequence[str] = (),
    *,
    bounds: Mapping[str, tuple[int, int]] | None = None,
    return_type: TypeInfo = INT,
) -> SpecIR:
    meta = SpecMeta(domain_bounds=dict(bounds or {}))
    return build_spec("f", params(**types), return_type, requires=list(requires), meta=meta)


def smtlib_spec(types: Mapping[str, TypeInfo], requires: Sequence[str]) -> SpecIR:
    """A spec whose preconditions are SMT-LIB2 terms (as the SMT-LIB adapter builds them)."""
    clauses = [
        Clause(kind=ClauseKind.REQUIRES, source=text, language=ClauseLanguage.SMTLIB)
        for text in requires
    ]
    return SpecIR(name="g", params=params(**types), return_type=INT, preconditions=clauses)


def draw(
    spec: SpecIR,
    config: AuditConfig,
    *,
    count: int | None = None,
    impl_ast: ast.FunctionDef | None = None,
) -> list[dict[str, Any]]:
    """:func:`sample_inputs`, typed for value arithmetic in assertions."""
    return sample_inputs(spec, config, count=count, impl_ast=impl_ast)


def conforms(value: Any, t: TypeInfo) -> bool:
    if t.kind is TypeKind.INT:
        return isinstance(value, int) and not isinstance(value, bool)
    if t.kind is TypeKind.REAL:
        return isinstance(value, float)
    if t.kind is TypeKind.BOOL:
        return isinstance(value, bool)
    if t.kind is TypeKind.STR:
        return isinstance(value, str)
    assert t.elem is not None
    return isinstance(value, list) and all(conforms(v, t.elem) for v in value)


def assert_valid(spec: SpecIR, samples: Sequence[Mapping[str, Any]]) -> None:
    """Every sample: exact parameter names (in order), types, bounds, preconditions; no repeats."""
    names = [p.name for p in spec.params]
    keys = [json.dumps(s, sort_keys=True) for s in samples]
    assert len(set(keys)) == len(keys), "duplicate samples"
    for sample in samples:
        assert list(sample) == names, sample
        for param in spec.params:
            assert conforms(sample[param.name], param.type), (param, sample)
        for name, (lo, hi) in spec.meta.domain_bounds.items():
            assert lo <= sample[name] <= hi, sample
        python = [c for c in spec.preconditions if c.expr is not None]
        assert all_hold(python, sample), sample


def function_def(source: str) -> ast.FunctionDef:
    node = ast.parse(textwrap.dedent(source)).body[0]
    assert isinstance(node, ast.FunctionDef)
    return node


WITHDRAW = spec_of(
    {"balance": INT, "amount": INT}, ["balance >= 0", "amount > 0", "amount <= balance"]
)
THREE_INTS = spec_of({"a": INT, "b": INT, "c": INT}, ["a <= b", "c > 0"])

VALIDITY_SPECS: dict[str, SpecIR] = {
    "withdraw": WITHDRAW,
    "three-ints": THREE_INTS,
    "no-preconditions": spec_of({"x": INT, "y": INT}),
    "domain-bounds": spec_of({"n": INT, "k": INT}, ["k <= n"], bounds={"n": (-5, 40), "k": (3, 9)}),
    "float": spec_of({"x": REAL, "y": REAL}, ["0.0 <= x <= 1.0", "y > x"]),
    "bool": spec_of({"p": BOOL, "q": BOOL, "n": INT}, ["p or q", "n != 0"]),
    "str": spec_of({"s": STR, "t": STR}, ["len(s) >= 2", "'b' in s", "t != s"]),
    "list": spec_of({"xs": seq_of(INT), "k": INT}, ["len(xs) > 0", "xs[0] > 3", "k < len(xs)"]),
    "list-float": spec_of({"xs": seq_of(REAL)}, ["len(xs) >= 2", "xs[0] < xs[1]"]),
    "list-str": spec_of({"ws": seq_of(STR)}, ["len(ws) > 1", "ws[0] != ws[1]"]),
    "list-bool": spec_of({"bs": seq_of(BOOL)}, ["len(bs) <= 5", "True in bs"]),  # 57 solutions
    "sorted-list": spec_of(
        {"xs": seq_of(INT)},
        ["len(xs) >= 2", "forall('i', 0, len(xs) - 1, xs[i] <= xs[i + 1])"],
    ),
    "partial": spec_of({"a": INT, "b": INT}, ["a // b > 1"]),
    "mixed": spec_of(
        {"x": INT, "r": REAL, "s": STR, "xs": seq_of(INT)},
        ["x > len(s)", "r < x", "len(xs) == x"],
        bounds={"x": (0, 6)},
    ),
}


# ---------------------------------------------------------------------------
# Validity, count, determinism
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", sorted(VALIDITY_SPECS))
def test_every_sample_satisfies_bounds_and_preconditions(name: str) -> None:
    spec = VALIDITY_SPECS[name]
    samples = draw(spec, CONFIG, count=40)
    assert_valid(spec, samples)
    assert len(samples) == 40, (name, len(samples))


@pytest.mark.parametrize("name", ["withdraw", "str", "list", "bool", "float", "sorted-list"])
def test_sampling_is_deterministic(name: str) -> None:
    spec = VALIDITY_SPECS[name]
    first = draw(spec, CONFIG, count=30)
    second = draw(spec, CONFIG, count=30)
    assert first == second


def test_sampling_in_a_fresh_process_gives_the_same_samples() -> None:
    script = textwrap.dedent(
        """
        import json, sys
        from custodes.config import AuditConfig
        from custodes.engines.sampling import sample_inputs
        from custodes.ir.schema import SpecIR
        spec = SpecIR.model_validate_json(sys.stdin.read())
        print(json.dumps(sample_inputs(spec, AuditConfig(), count=60)))
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        input=WITHDRAW.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    assert json.loads(done.stdout) == draw(WITHDRAW, CONFIG, count=60)


UNRELATED_MODULE = """\
\"\"\"A user module that has nothing to do with the audited function.\"\"\"

MAGIC = 777
LIMITS = (13, 4242, -99, 3.25, "777", "needle")
"""

IMPORT_PROBE = textwrap.dedent(
    """
    import json, os, sys
    sys.dont_write_bytecode = True  # only Custodes may write into the working directory
    sys.path.insert(0, os.getcwd())
    from custodes import api
    from custodes.config import AuditConfig
    from custodes.engines.sampling import sample_inputs
    from custodes.ir.schema import SpecIR

    spec = SpecIR.model_validate_json(sys.argv[1])
    source = sys.argv[2]

    def observe():
        [report] = api.verify_source(source)
        return {
            "samples": sample_inputs(spec, AuditConfig(), count=200),
            "status": report.status.value,
            "tested": report.samples_tested,
            "counterexample": None
            if report.counterexample is None
            else report.counterexample.model_dump(mode="json"),
        }

    before = observe()
    import unrelated_constants  # noqa: F401
    print(json.dumps({"before": before, "after": observe()}))
    """
)

ONLY_777_FAILS = """\
from custodes import ensures, requires


@requires("0 <= x <= 1000")
@ensures("result == x")
def f(x: int) -> int:
    if str(x) == "777":
        return 0
    return x
"""
"""Violated on one input that neither Z3's boundaries nor the sampler single out."""


def test_importing_an_unrelated_module_does_not_change_samples_or_verdicts(
    tmp_path: Path,
) -> None:
    """Regression (MCP-1/MCP-7): the input generator must not read the process's other modules.

    Hypothesis 6.171 mixed literals of every "local" module in ``sys.modules``
    into its draws, so importing an unrelated module that contains ``777`` turned
    this ``verified_bounded`` verdict into ``violated`` at ``x=777``; it also
    wrote a ``.hypothesis`` cache into the working directory.
    """
    (tmp_path / "unrelated_constants.py").write_text(UNRELATED_MODULE, encoding="utf-8")
    spec = spec_of({"x": INT}, ["0 <= x", "x <= 1000"])
    done = subprocess.run(
        [sys.executable, "-c", IMPORT_PROBE, spec.model_dump_json(), ONLY_777_FAILS],
        capture_output=True,
        text=True,
        check=True,
        timeout=600,
        cwd=tmp_path,
    )
    observed = json.loads(done.stdout)
    assert observed["after"] == observed["before"]
    assert observed["before"]["samples"] == draw(spec, AuditConfig(), count=200)
    assert observed["before"]["status"] == "verified_bounded"
    assert {"x": 777} not in observed["before"]["samples"]
    assert sorted(path.name for path in tmp_path.iterdir()) == ["unrelated_constants.py"]


def test_the_random_seed_drives_the_generated_inputs() -> None:
    """``random_seed`` (``--seed``) changes the random source; the same seed repeats it (G12)."""
    wide = spec_of({"x": INT, "y": INT, "s": STR}, ["x > y"], bounds={"x": (-(10**9), 10**9)})
    first = draw(wide, AuditConfig(random_seed=1), count=120)
    again = draw(wide, AuditConfig(random_seed=1), count=120)
    other = draw(wide, AuditConfig(random_seed=2), count=120)
    assert first == again
    assert first != other
    assert_valid(wide, first)
    assert_valid(wide, other)
    # the random source on its own (the Z3 sources were already seeded): Hypothesis's
    # draws ignored the seed, these depend on it
    from custodes.engines import sampling

    def random_only(seed: int) -> list[dict[str, Any]]:
        collector = sampling._Collector(wide, 60)
        sampling._random_source(wide, AuditConfig(random_seed=seed), collector)
        assert collector.full
        return collector.samples

    assert random_only(1) == random_only(1)
    assert random_only(1) != random_only(2)


@pytest.mark.fresh_process
def test_loading_smtlib_files_does_not_change_the_inputs_sampled_afterwards() -> None:
    """Samples do not depend on the SMT-LIB files loaded earlier in the same process (ADR 0019).

    Z3's parser stores ``define-fun`` helpers and ``:named`` names in the context that parses,
    and translating a term out of that context copies them into the target.  The adapter used
    to parse in Z3's main context, so every later query (built there, solved in a fresh
    context) carried them, and Z3 returned other models: a directory audit or an MCP session
    sampled other inputs once an ``.smt2`` file had been loaded.  Runs in a fresh interpreter,
    because ``before`` needs a main context that nothing has parsed in.
    """
    wide = spec_of({"x": INT, "y": INT, "s": STR}, ["x > y"], bounds={"x": (-(10**9), 10**9)})
    before = draw(wide, AuditConfig(random_seed=1), count=120)
    for fixture in ("smt_withdraw.smt2", "smt_clamp.smt2", "smt_lists.smt2"):
        result = load_path(Path(__file__).parent / "fixtures" / fixture)
        assert result.units
        assert draw(wide, AuditConfig(random_seed=1), count=120) == before, fixture


def test_samples_are_the_same_inside_a_hypothesis_test() -> None:
    """The Hypothesis source must not trip ``nested_given`` nor change inside ``@given``."""
    expected = draw(THREE_INTS, CONFIG, count=120)
    seen: list[list[dict[str, Any]]] = []

    @settings(max_examples=2, derandomize=True, database=None, deadline=None)
    @given(st.integers())
    def outer(_: int) -> None:
        seen.append(draw(THREE_INTS, CONFIG, count=120))

    outer()
    assert seen
    assert all(s == expected for s in seen)


@pytest.mark.parametrize("count", [1, 2, 5, 37])
def test_count_is_respected(count: int) -> None:
    samples = draw(THREE_INTS, CONFIG, count=count)
    assert len(samples) == count
    assert_valid(THREE_INTS, samples)


def test_default_count_is_config_dynamic_samples() -> None:
    config = AuditConfig(dynamic_samples=23)
    samples = draw(THREE_INTS, config)
    assert len(samples) == 23
    assert_valid(THREE_INTS, samples)


def test_zero_count_returns_nothing_and_negative_count_is_an_error() -> None:
    assert draw(THREE_INTS, CONFIG, count=0) == []
    with pytest.raises(ValueError, match="count"):
        draw(THREE_INTS, CONFIG, count=-1)


def test_returned_samples_are_independent_objects() -> None:
    spec = spec_of({"xs": seq_of(INT)})
    first = draw(spec, CONFIG, count=20)
    snapshot = json.dumps(first)
    for sample in first:
        xs = sample["xs"]
        assert isinstance(xs, list)
        xs.append(99)
    assert json.dumps(draw(spec, CONFIG, count=20)) == snapshot


# ---------------------------------------------------------------------------
# Boundary atoms (preconditions and implementation branches)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("count", [8, 12, 200])
def test_precondition_boundaries_are_hit(count: int) -> None:
    samples = draw(WITHDRAW, CONFIG, count=count)
    assert_valid(WITHDRAW, samples)
    gaps = {s["balance"] - s["amount"] for s in samples}
    assert 0 in gaps, samples
    assert 1 in gaps, samples
    assert any(s["amount"] == 1 for s in samples), samples


def test_boundaries_far_from_zero_are_hit() -> None:
    spec = spec_of({"x": INT, "y": INT}, ["x >= 5000", "y < x - 300"])
    samples = draw(spec, CONFIG, count=10)
    assert_valid(spec, samples)
    assert any(s["x"] == 5000 for s in samples), samples
    assert any(s["x"] == 5001 for s in samples), samples
    assert any(s["y"] == s["x"] - 301 for s in samples), samples


def test_float_boundaries_are_hit() -> None:
    spec = spec_of({"x": REAL, "y": REAL}, ["x < y + 2.5"])
    samples = draw(spec, CONFIG, count=12)
    assert_valid(spec, samples)
    assert any(s["x"] - s["y"] == 1.5 for s in samples), samples


def test_length_boundaries_of_list_and_str_parameters_are_hit() -> None:
    spec = spec_of({"xs": seq_of(INT), "s": STR}, ["len(xs) >= 3", "len(s) < 4"])
    samples = draw(spec, CONFIG, count=12)
    assert_valid(spec, samples)
    lengths = {len(s["xs"]) for s in samples}
    assert {3, 4} <= lengths, samples
    assert 3 in {len(s["s"]) for s in samples}, samples


IMPL = '''
def classify(x: int, y: int, n: int) -> int:
    """Branch tests on parameters, mixed with locals and calls."""
    total = x + y
    if x > 37:
        return 1
    elif y <= -12 and total > 0:
        return 2
    while n >= 99:
        n = n - 1
    assert y != 55
    z = 3 if x - y == 20 else 4
    if helper(x) > 3:
        return 5
    if (x < -40) == (total > 2):
        return 6
    return z
'''


def test_implementation_branch_boundaries_are_hit() -> None:
    spec = spec_of({"x": INT, "y": INT, "n": INT})
    samples = draw(spec, CONFIG, count=40, impl_ast=function_def(IMPL))
    assert_valid(spec, samples)
    xs = {s["x"] for s in samples}
    ys = {s["y"] for s in samples}
    ns = {s["n"] for s in samples}
    assert {36, 37, 38} <= xs, sorted(xs)  # if x > 37
    assert {-13, -12, -11} <= ys, sorted(ys)  # y <= -12 (beside a test on a local)
    assert {98, 99, 100} <= ns, sorted(ns)  # while n >= 99
    assert {54, 55, 56} <= ys, sorted(ys)  # assert y != 55
    assert {-41, -40, -39} <= xs, sorted(xs)  # comparison nested in a test with a local
    diffs = {s["x"] - s["y"] for s in samples}
    assert {19, 20, 21} <= diffs, sorted(diffs)  # ternary test


def test_implementation_atoms_are_not_used_without_impl_ast() -> None:
    spec = spec_of({"x": INT, "y": INT, "n": INT})
    samples = draw(spec, CONFIG, count=40)
    assert not {36, 37, 38} <= {s["x"] for s in samples}


def test_implementation_tests_on_unsupported_or_local_expressions_are_ignored() -> None:
    impl = function_def(
        """
        def f(xs: list[int], k: int) -> int:
            acc = 0
            for v in xs:
                if v > acc:
                    acc = v
            if [v for v in xs if v > 3]:
                return 0
            if xs[1:] == xs:
                return 1
            g = lambda k: k > 1000
            if not xs:
                return 2
            return acc if k > 7 else -1
        """
    )
    spec = spec_of({"xs": seq_of(INT), "k": INT}, ["k >= 0"])
    samples = draw(spec, CONFIG, count=30, impl_ast=impl)
    assert_valid(spec, samples)
    assert {7, 8} <= {s["k"] for s in samples}
    assert any(s["xs"] == [] for s in samples)


def test_quantifier_bodies_do_not_contribute_atoms_over_bound_variables() -> None:
    spec = spec_of(
        {"xs": seq_of(INT), "k": INT},
        ["0 <= k < len(xs)", "forall('i', 0, len(xs), xs[i] >= k)", "xs[k] > 2"],
    )
    samples = draw(spec, CONFIG, count=20)
    assert_valid(spec, samples)
    assert len(samples) == 20
    assert 0 in {s["k"] for s in samples}  # atom 0 <= k (outside the quantifier) is hit


# ---------------------------------------------------------------------------
# Few, no or awkward solutions
# ---------------------------------------------------------------------------


def test_a_single_solution_is_returned_alone() -> None:
    spec = spec_of({"x": INT}, ["x == 7"])
    assert draw(spec, CONFIG, count=50) == [{"x": 7}]


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        (spec_of({"x": INT}, ["0 <= x <= 2"]), [{"x": 0}, {"x": 1}, {"x": 2}]),
        (
            spec_of({"p": BOOL, "q": BOOL}, ["p or q"]),
            [{"p": False, "q": True}, {"p": True, "q": False}, {"p": True, "q": True}],
        ),
        (spec_of({"s": STR}, ["s == 'hi' or s == 'yo'"]), [{"s": "hi"}, {"s": "yo"}]),
        (
            spec_of({"xs": seq_of(INT)}, ["len(xs) == 2", "xs[0] == 4", "xs[1] == xs[0] - 2"]),
            [{"xs": [4, 2]}],
        ),
        (spec_of({}, ["1 < 2"]), [{}]),
    ],
)
def test_all_solutions_of_a_finite_precondition_are_found(
    spec: SpecIR, expected: list[dict[str, Any]]
) -> None:
    samples = draw(spec, CONFIG, count=50)
    assert_valid(spec, samples)
    key = lambda s: json.dumps(s, sort_keys=True)  # noqa: E731
    assert sorted(samples, key=key) == sorted(expected, key=key)


def test_domain_bounds_are_respected_and_enumerated() -> None:
    spec = spec_of({"n": INT}, bounds={"n": (10, 20)})
    samples = draw(spec, CONFIG, count=50)
    assert_valid(spec, samples)
    assert sorted(s["n"] for s in samples) == list(range(10, 21))


def test_domain_bounds_of_unbounded_and_bounded_parameters_are_both_respected() -> None:
    spec = spec_of({"n": INT, "m": INT}, ["m > n"], bounds={"n": (-3, 3)})
    samples = draw(spec, CONFIG, count=100)
    assert_valid(spec, samples)
    assert len(samples) == 100
    assert {-3, 3} <= {s["n"] for s in samples}


@pytest.mark.parametrize(
    "spec",
    [
        spec_of({"x": INT}, ["x > 0", "x < 0"]),
        spec_of({"xs": seq_of(INT)}, ["len(xs) < 0"]),
        spec_of({"s": STR}, ["len(s) == 2", "s + s == 'abc'"]),
        spec_of({"x": INT}, ["x > 3"], bounds={"x": (0, 3)}),
        spec_of({}, ["1 > 2"]),
    ],
)
def test_unsatisfiable_preconditions_give_no_samples(spec: SpecIR) -> None:
    assert draw(spec, CONFIG, count=20) == []


def test_evaluation_limits_skip_candidates_instead_of_raising() -> None:
    # Every valid n needs more than MAX_QUANTIFIER_RANGE body evaluations concretely.
    spec = spec_of({"n": INT}, ["n > 2000000", "forall('i', 0, n, i >= 0)"])
    assert draw(spec, CONFIG, count=5) == []


def test_models_that_are_not_floats_are_skipped() -> None:
    # Z3 reals satisfy x > 1e309; no Python float does (1e308 * 10.0 is inf).
    spec = spec_of({"x": REAL}, ["x > 1e308 * 10.0"])
    assert draw(spec, CONFIG, count=5) == []


def test_real_models_that_drift_when_converted_to_float_are_filtered() -> None:
    spec = spec_of({"x": REAL}, ["x + 0.1 == 0.3"])
    samples = draw(spec, CONFIG, count=5)
    assert_valid(spec, samples)  # x = 1/5 is a Z3 model, but 0.2 + 0.1 != 0.3 in Python


def test_partial_preconditions_only_admit_defined_inputs() -> None:
    spec = VALIDITY_SPECS["partial"]
    samples = draw(spec, CONFIG, count=60)
    assert_valid(spec, samples)
    assert all(s["b"] != 0 for s in samples)


# ---------------------------------------------------------------------------
# Parameter types
# ---------------------------------------------------------------------------


def test_str_samples_are_printable_and_varied() -> None:
    spec = VALIDITY_SPECS["str"]
    samples = draw(spec, CONFIG, count=60)
    assert_valid(spec, samples)
    for sample in samples:
        assert set(sample["s"]) <= PRINTABLE, sample
        assert set(sample["t"]) <= PRINTABLE, sample
    assert len({s["s"] for s in samples}) >= 10
    assert any(s["t"] == "" for s in samples)


def test_list_samples_are_short_varied_and_include_boundary_shapes() -> None:
    spec = spec_of({"xs": seq_of(INT)})
    samples = draw(spec, CONFIG, count=80)
    assert_valid(spec, samples)
    values = [s["xs"] for s in samples]
    for shape in ([], [0], [1, 2, 3], [3, 2, 1], [-1, 0, 1], [5, 5]):
        assert shape in values
    assert all(len(v) <= 8 for v in values)
    assert len({len(v) for v in values}) >= 5


def test_quantified_list_preconditions_give_valid_samples() -> None:
    spec = VALIDITY_SPECS["sorted-list"]
    samples = draw(spec, CONFIG, count=40)
    assert_valid(spec, samples)
    assert len(samples) == 40
    assert any(len(s["xs"]) == 2 for s in samples)


MAXIMUM_PRE = spec_of(
    {"xs": seq_of(INT), "m": INT},
    [
        "len(xs) > 0",
        "forall('i', 0, len(xs), m >= xs[i])",
        "exists('i', 0, len(xs), m == xs[i])",
    ],
)


def test_preconditions_z3_cannot_decide_unbounded_are_sampled_via_the_bounded_retry() -> None:
    """``m`` is the maximum of ``xs``: Z3 says ``unknown`` ("incomplete quantifiers").

    Run in a fresh process, because Z3 keeps some process-wide state and the
    unbounded answer was observed to change after unrelated queries
    (engines/search.py).  Few boundary values and almost no Hypothesis examples
    satisfy this precondition, so the samples come from bounded Z3 models.
    """
    script = textwrap.dedent(
        """
        import json, sys
        from custodes.config import AuditConfig
        from custodes.engines.sampling import sample_inputs
        from custodes.ir.schema import SpecIR
        from custodes.ir.z3_encoder import encode_spec
        from custodes.solver import check
        spec = SpecIR.model_validate_json(sys.stdin.read())
        enc = encode_spec(spec)
        status = check([enc.domain, enc.precondition()], AuditConfig()).status.value
        print(json.dumps({"status": status, "samples": sample_inputs(spec, AuditConfig(), count=30)}))
        """
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        input=MAXIMUM_PRE.model_dump_json(),
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    result = json.loads(done.stdout)
    assert result["status"] == "unknown"  # pinned for the installed Z3, as in test_search.py
    samples = result["samples"]
    assert_valid(MAXIMUM_PRE, samples)
    assert len(samples) == 30
    assert len({len(s["xs"]) for s in samples}) >= 3


def test_a_timing_out_unbounded_precondition_costs_one_timeout_not_one_per_sample() -> None:
    """All-distinct elements: the unbounded query times out; later queries skip it."""
    spec = spec_of(
        {"xs": seq_of(INT)},
        [
            "len(xs) >= 3",
            "forall('i', 0, len(xs), forall('j', 0, len(xs), implies(i != j, xs[i] != xs[j])))",
        ],
    )
    config = AuditConfig(timeout_ms=1000)
    start = time.perf_counter()
    samples = draw(spec, config, count=30)
    elapsed = time.perf_counter() - start
    assert_valid(spec, samples)
    assert len(samples) == 30
    assert elapsed < 8.0, elapsed  # one query per sample would wait about 14 timeouts


def test_a_single_solution_of_a_quantified_precondition_is_found() -> None:
    spec = spec_of({"xs": seq_of(INT)}, ["len(xs) == 2", "forall('i', 0, len(xs), xs[i] == 7)"])
    assert draw(spec, CONFIG, count=10) == [{"xs": [7, 7]}]


def test_list_of_str_inputs_are_enumerated_by_z3() -> None:
    """Hardly any boundary value or Hypothesis example fits; Z3 blocking must deliver.

    Blocking a ``list[str]`` model with a sequence-literal disequality made Z3
    time out after a few samples; the element-wise blocking clause does not.
    """
    spec = spec_of({"ws": seq_of(STR)}, ["len(ws) == 3", "ws[0] != ws[1]", "ws[2] == 'zz'"])
    start = time.perf_counter()
    samples = draw(spec, AuditConfig(timeout_ms=2000), count=12)
    elapsed = time.perf_counter() - start
    assert_valid(spec, samples)
    assert len(samples) == 12  # literal blocking: 1 sample, then two 2 s timeouts
    for sample in samples:
        assert all(set(w) <= PRINTABLE for w in sample["ws"])
    assert elapsed < 4.0, elapsed


def test_bool_parameters_take_both_values() -> None:
    spec = spec_of({"p": BOOL, "n": INT}, ["n >= 0"])
    samples = draw(spec, CONFIG, count=20)
    assert_valid(spec, samples)
    assert {s["p"] for s in samples} == {False, True}


def test_float_samples_include_boundary_values() -> None:
    spec = spec_of({"x": REAL})
    samples = draw(spec, CONFIG, count=40)
    assert_valid(spec, samples)
    values = {s["x"] for s in samples}
    assert {0.0, 0.5, -0.5, 1.0, -1.0, 100.0, -100.0} <= values


def test_int_samples_spread_over_the_default_bound() -> None:
    spec = spec_of({"a": INT, "b": INT, "c": INT})
    samples = draw(spec, CONFIG, count=200)
    assert_valid(spec, samples)
    for name in "abc":
        values = {s[name] for s in samples}
        assert len(values) >= 40, (name, len(values))
        assert {0, 1, -1, 1000, -1000} <= values
        assert any(200 < abs(v) < 1000 for v in values)


# ---------------------------------------------------------------------------
# SMT-LIB preconditions (Z3 sources only)
# ---------------------------------------------------------------------------


def test_smtlib_preconditions_are_sampled_with_z3_only() -> None:
    spec = smtlib_spec({"x": INT}, ["(and (>= x 0) (< x 5))"])
    samples = draw(spec, CONFIG, count=20)
    assert sorted(s["x"] for s in samples) == [0, 1, 2, 3, 4]


def test_smtlib_boundary_atoms_are_hit() -> None:
    spec = smtlib_spec(
        {"balance": INT, "amount": INT},
        ["(>= balance 0)", "(> amount 0)", "(<= amount balance)"],
    )
    samples = draw(spec, CONFIG, count=10)
    assert len(samples) == 10
    for s in samples:
        assert s["balance"] >= 0, s
        assert 0 < s["amount"] <= s["balance"], s
    gaps = {s["balance"] - s["amount"] for s in samples}
    assert {0, 1} <= gaps


def test_smtlib_preconditions_with_domain_bounds() -> None:
    spec = smtlib_spec({"x": INT, "y": INT}, ["(< x y)"]).model_copy(
        update={"meta": SpecMeta(domain_bounds={"x": (0, 4), "y": (0, 4)})}
    )
    samples = draw(spec, CONFIG, count=50)
    pairs = sorted((s["x"], s["y"]) for s in samples)
    assert pairs == [(x, y) for x in range(5) for y in range(5) if x < y]


def test_unsatisfiable_smtlib_preconditions_give_no_samples() -> None:
    spec = smtlib_spec({"x": INT}, ["(> x 0)", "(< x 0)"])
    assert draw(spec, CONFIG, count=10) == []


# ---------------------------------------------------------------------------
# Speed
# ---------------------------------------------------------------------------


def test_two_hundred_samples_of_a_three_int_spec_take_a_few_seconds() -> None:
    start = time.perf_counter()
    samples = draw(THREE_INTS, CONFIG, count=200)
    elapsed = time.perf_counter() - start
    assert len(samples) == 200
    assert_valid(THREE_INTS, samples)
    assert elapsed < 10.0, elapsed


@settings(
    max_examples=15,
    derandomize=True,
    database=None,
    deadline=None,
    suppress_health_check=list(HealthCheck),
)
@given(
    lo=st.integers(-50, 50),
    width=st.integers(0, 30),
    offset=st.integers(-5, 5),
)
def test_random_interval_specs_give_valid_samples_on_their_boundaries(
    lo: int, width: int, offset: int
) -> None:
    hi = lo + width
    spec = spec_of({"x": INT, "y": INT}, [f"{lo} <= x", f"x <= {hi}", f"y == x + {offset}"])
    samples = draw(spec, CONFIG, count=12)
    assert_valid(spec, samples)
    assert len(samples) == min(12, width + 1)
    xs = {s["x"] for s in samples}
    assert lo in xs
    if width + 1 <= 12:
        assert xs == set(range(lo, hi + 1))


# ---------------------------------------------------------------------------
# Regressions from the adversarial review
# ---------------------------------------------------------------------------


def test_smtlib_let_dags_are_walked_once_per_shared_term() -> None:
    """F7: `(let ((a1 (+ x x))) (let ((a2 (+ a1 a1))) ...))` is a DAG of 40 nodes
    whose tree has 2**40 paths; the atom walk must visit each shared term once."""
    from custodes.adapters.smtlib_adapter import load_smtlib_source

    body = "(> a40 0)"
    for k in range(40, 0, -1):
        prev = "x" if k == 1 else f"a{k - 1}"
        body = f"(let ((a{k} (+ {prev} {prev}))) {body})"
    source = (
        "(declare-const x Int)\n(declare-const result Int)\n"
        f"(assert (! (and {body} (< x 100)) :named pre_doubling))\n(assert (= result x))\n"
    )
    [unit] = load_smtlib_source(source, origin="dag.smt2")
    start = time.monotonic()
    samples = sample_inputs(unit.spec, CONFIG, count=10)
    assert time.monotonic() - start < 30
    assert samples
    assert all(0 < s["x"] < 100 for s in samples)


@pytest.mark.parametrize("requires", [["2.5 < x < 3.0"], ["x >= 0.25", "x <= 0.75"]])
def test_float_samples_spread_over_a_narrow_interval(requires: list[str]) -> None:
    """F5: minimising |x| drove every Z3 model to the interval's lower end
    (2.500000000000001, 2.5000000000002274, ...), so a bug on most of the
    interval (x > 2.51) was never executed; floats must spread over it."""
    spec = spec_of({"x": REAL}, requires, return_type=REAL)
    samples = draw(spec, CONFIG, count=30)
    assert_valid(spec, samples)
    xs = sorted(s["x"] for s in samples)
    assert len(xs) >= 20
    lo, hi = (2.5, 3.0) if "2.5" in requires[0] else (0.25, 0.75)
    width = hi - lo
    # Every quarter of the interval holds a sample.
    for quarter in range(4):
        start = lo + quarter * width / 4
        assert any(start <= x <= start + width / 4 for x in xs), (quarter, xs)


# ---------------------------------------------------------------------------
# The random source's distribution (review findings SAMP-1, SAMP-2, SAMP-3)
# ---------------------------------------------------------------------------

INT64 = (-(2**63), 2**63 - 1)
UINT64 = (0, 2**64 - 1)


@pytest.mark.parametrize("bounds", [INT64, UINT64], ids=["int64", "uint64"])
def test_wide_int_domains_are_sampled_at_every_byte_size(bounds: tuple[int, int]) -> None:
    """SAMP-1: magnitudes between about 2**17 and 2**48 were never drawn in a 64-bit domain.

    Code that breaks at one byte size (a 32-bit field, a varint width table)
    needs inputs of that size; every byte size from 1 to 8 must be present.
    """
    spec = spec_of({"n": INT}, bounds={"n": bounds})
    samples = draw(spec, CONFIG, count=200)
    assert_valid(spec, samples)
    sizes = {(abs(s["n"]).bit_length() + 7) // 8 for s in samples}
    assert set(range(1, 9)) <= sizes, sorted(sizes)


VARINT_ROUNDTRIP = """\
from custodes import ensures, spec_meta

_WIDTH = {0: 1, 1: 1, 2: 2, 3: 4, 4: 3, 5: 8, 6: 8, 7: 8, 8: 8}  # bug: 4 -> 3 (should be 4)


@spec_meta(domain_bounds={"n": (-9223372036854775808, 9223372036854775807)})
@ensures("result == n")
def roundtrip(n: int) -> int:
    width = _WIDTH[min((abs(n).bit_length() + 8) // 8, 8)]
    data = n.to_bytes(width, "big", signed=True)
    return int.from_bytes(data, "big", signed=True)
"""
"""Overflows for every ``n`` of 24 to 31 bits (a two's-complement field one byte too short)."""


@pytest.mark.parametrize("seed", [42, 0, 1])
def test_a_bug_at_one_byte_size_of_a_64_bit_domain_is_found(seed: int) -> None:
    """SAMP-1 end to end: the varint width bug was reported VERIFIED_BOUNDED with every seed."""
    from custodes.api import verify_source

    [report] = verify_source(VARINT_ROUNDTRIP, config=AuditConfig(random_seed=seed))
    assert report.status.value == "violated", report
    assert report.counterexample is not None
    n = report.counterexample.inputs["n"]
    assert isinstance(n, int)
    assert 24 <= abs(n).bit_length() <= 31


def test_float_samples_reach_tiny_magnitudes() -> None:
    """SAMP-2: the smallest float magnitudes were about 1e-24; underflow needs |x| < 1.5e-162."""
    scalar = spec_of({"x": REAL}, ["x != 0.0"])
    listed = spec_of({"xs": seq_of(REAL)})
    xs = [s["x"] for s in draw(scalar, CONFIG, count=200)]
    elements = [v for s in draw(listed, CONFIG, count=200) for v in s["xs"]]
    for values in (xs, elements):
        assert any(0.0 < abs(v) < 1e-300 for v in values), min(abs(v) for v in values if v)
        assert any(0.0 < abs(v) < 2.3e-308 for v in values)  # subnormals and float_info.min


INVERSE_SQUARE = """\
from custodes import ensures, requires


@requires("x != 0.0")
@ensures("result > 0.0")
def inverse_square(x: float) -> float:
    total = 0.0
    for _ in range(1):
        total += 1.0 / (x * x)
    return total
"""
"""Raises ZeroDivisionError for every ``x`` whose square underflows to 0 (|x| < ~1.5e-162)."""


def test_an_underflow_bug_is_found() -> None:
    """SAMP-2 end to end: reported VERIFIED_BOUNDED before (no input was small enough)."""
    from custodes.api import verify_source

    [report] = verify_source(INVERSE_SQUARE, config=CONFIG)
    assert report.status.value == "violated", report
    assert report.counterexample is not None
    x = report.counterexample.inputs["x"]
    assert isinstance(x, float)
    assert 0.0 < abs(x) < 1.5e-162


@pytest.mark.parametrize("bound", [10**400, 2**1024], ids=["10**400", "2**1024"])
def test_a_default_int_bound_beyond_the_float_range_still_samples_floats(bound: int) -> None:
    """SAMP-3: ``float(default_int_bound)`` raised OverflowError for ``float`` and ``list[float]``."""
    config = AuditConfig(default_int_bound=bound)
    for types in ({"x": REAL}, {"xs": seq_of(REAL)}, {"n": INT, "x": REAL}):
        spec = spec_of(types)
        samples = draw(spec, config, count=20)
        assert len(samples) == 20
        assert_valid(spec, samples)
        for sample in samples:
            for value in sample.values():
                for item in value if isinstance(value, list) else [value]:
                    assert not isinstance(item, float) or math.isfinite(item)
