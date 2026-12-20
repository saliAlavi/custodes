"""Tests for the deterministic mutant generator, :mod:`custodes.engines.mutants`.

SPECS.md §6 Engine 2 step 1 and ARCHITECTURE.md §4.6.  The generator is pure
AST manipulation, so these tests need neither Z3 nor the sandbox.  Each family
is checked by the exact set of mutated snippets it produces; mutant trees are
checked to be single-point changes of the body (decorators, defaults,
annotations and the docstring untouched) whose source re-parses to the same
tree, so that what the sandbox runs is what Z3 analyses.
"""

from __future__ import annotations

import ast
import doctest
import textwrap

import pytest

from custodes.engines import mutants as mutants_module
from custodes.engines.mutants import (
    SELECTION_ORDER,
    GeneratedMutant,
    MutantSet,
    generate_mutants,
    mutant_module_source,
    mutant_rebinding_source,
)
from custodes.ir.schema import BOOL, INT, REAL, STR, TypeInfo, seq_of
from custodes.reporting.models import MutationOperator

ARITHMETIC = MutationOperator.ARITHMETIC
RELATIONAL = MutationOperator.RELATIONAL
CONSTANT = MutationOperator.CONSTANT
BRANCH = MutationOperator.BRANCH
BOOLEAN = MutationOperator.BOOLEAN
RETURN = MutationOperator.RETURN


def function(source: str) -> ast.FunctionDef:
    """The single top-level ``def`` of ``source``."""
    [fn] = ast.parse(textwrap.dedent(source)).body
    assert isinstance(fn, ast.FunctionDef)
    return fn


def mutants_of(source: str, return_type: TypeInfo = INT, **kwargs: int) -> MutantSet:
    fn = function(source)
    before = ast.dump(fn, include_attributes=True)
    result = generate_mutants(fn, return_type, **kwargs)
    assert ast.dump(fn, include_attributes=True) == before, "the input tree was modified"
    for mutant in result.mutants:
        check_mutant(fn, mutant, result)
    return result


def changes(result: MutantSet, family: MutationOperator) -> list[tuple[str, str]]:
    """``(original, mutated)`` snippets of the mutants of one family, in order."""
    return [(m.original, m.mutated) for m in result.mutants if m.operator is family]


def dump_or_none(node: ast.AST | None) -> str | None:
    return ast.dump(node) if node is not None else None


def check_mutant(original: ast.FunctionDef, mutant: GeneratedMutant, result: MutantSet) -> None:
    """Properties every generated mutant has."""
    tree = mutant.tree
    assert mutant.source == ast.unparse(tree)
    assert mutant.source != result.original_source
    # What the sandbox runs (the unparsed text) is the tree Z3 analyses.
    reparsed = ast.parse(mutant.source).body[0]
    assert ast.dump(reparsed) == ast.dump(tree)
    # Only the body changes; the def line and the docstring do not.
    assert ast.dump(ast.Module(tree.decorator_list, [])) == ast.dump(
        ast.Module(original.decorator_list, [])
    )
    assert ast.dump(tree.args) == ast.dump(original.args)
    assert dump_or_none(tree.returns) == dump_or_none(original.returns)
    assert ast.get_docstring(tree) == ast.get_docstring(original)
    assert mutant.diff.startswith("--- original\n+++ mutant\n@@ ")
    assert mutant.description.endswith(f"`{mutant.original}` -> `{mutant.mutated}`")
    if mutant.line is not None:
        assert mutant.description.startswith(f"line {mutant.line}: ")
    # Every node of the mutant has a position (the translator reports line numbers).
    for node in ast.walk(tree):
        if isinstance(node, (ast.expr, ast.stmt)):
            assert isinstance(node.lineno, int)


# ---------------------------------------------------------------------------
# Families
# ---------------------------------------------------------------------------


def test_arithmetic_operators() -> None:
    result = mutants_of(
        """
        def f(a: int, b: int) -> int:
            w = a + b
            x = a - b
            y = a * b
            z = a // b
            v = a % b
            return w
        """
    )
    assert changes(result, ARITHMETIC) == [
        ("a + b", "a - b"),
        ("a + b", "a * b"),
        ("a - b", "a + b"),
        ("a * b", "a // b"),
        ("a // b", "a * b"),
    ]


def test_augmented_assignments_are_arithmetic_sites() -> None:
    result = mutants_of(
        """
        def f(a: int, b: int) -> int:
            s = a
            s += b
            s -= b
            s *= b
            s //= b
            return s
        """
    )
    assert changes(result, ARITHMETIC) == [
        ("s += b", "s -= b"),
        ("s += b", "s *= b"),
        ("s -= b", "s += b"),
        ("s *= b", "s //= b"),
        ("s //= b", "s *= b"),
    ]


def test_relational_operators() -> None:
    result = mutants_of(
        """
        def f(a: int, b: int) -> bool:
            p = a < b
            q = a <= b
            r = a > b
            s = a >= b
            t = a == b
            u = a != b
            v = a is b
            return p
        """,
        BOOL,
    )
    assert changes(result, RELATIONAL) == [
        ("a < b", "a <= b"),
        ("a < b", "a > b"),
        ("a <= b", "a < b"),
        ("a > b", "a >= b"),
        ("a > b", "a < b"),
        ("a >= b", "a > b"),
        ("a == b", "a != b"),
        ("a != b", "a == b"),
    ]


def test_each_operator_of_a_chained_comparison_is_mutated_alone() -> None:
    result = mutants_of(
        """
        def f(x: int, n: int) -> bool:
            return 0 <= x < n
        """,
        BOOL,
    )
    assert changes(result, RELATIONAL) == [
        ("0 <= x < n", "0 < x < n"),
        ("0 <= x < n", "0 <= x <= n"),
        ("0 <= x < n", "0 <= x > n"),
    ]


def test_integer_constants_skip_no_ops_and_duplicates() -> None:
    result = mutants_of(
        """
        def f(x: int) -> int:
            a = 5
            b = 0
            c = 1
            return a + b + c + x
        """
    )
    assert changes(result, CONSTANT) == [
        ("a = 5", "a = 6"),
        ("a = 5", "a = 4"),
        ("a = 5", "a = 0"),
        ("b = 0", "b = 1"),
        ("b = 0", "b = -1"),  # 0 -> 0 is a no-op
        ("c = 1", "c = 2"),
        ("c = 1", "c = 0"),  # c - 1 and 0 are the same mutant
    ]


def test_negative_constants_keep_their_meaning_when_unparsed() -> None:
    # A negative literal must not unparse as `-1 ** 2`, which Python reads as -(1 ** 2).
    result = mutants_of(
        """
        def f(x: int) -> int:
            return x + 0 ** 2
        """
    )
    sources = [m.source for m in result.mutants if m.operator is CONSTANT]
    assert any("(-1) ** 2" in source for source in sources)
    # check_mutant re-parsed every mutant's source to the very same tree.


def test_bool_and_other_literals_are_not_constant_sites() -> None:
    result = mutants_of(
        """
        def f(x: int) -> bool:
            a = True
            b = 2.5
            c = "3"
            d = None
            return a and x > 0
        """,
        BOOL,
    )
    constants = changes(result, CONSTANT)
    assert constants == [("x > 0", "x > 1"), ("x > 0", "x > -1")]


def test_if_elif_tests_become_true_and_false() -> None:
    result = mutants_of(
        """
        def f(x: int) -> int:
            if x > 10:
                return 1
            elif x < 5:
                return 2
            else:
                if x == 7:
                    return 3
            return 4
        """
    )
    assert changes(result, BRANCH) == [
        ("if x > 10", "if True"),
        ("if x > 10", "if False"),
        ("elif x < 5", "elif True"),
        ("elif x < 5", "elif False"),
        ("if x == 7", "if True"),
        ("if x == 7", "if False"),
    ]


def test_a_literal_true_test_has_no_true_mutant() -> None:
    result = mutants_of(
        """
        def f(x: int) -> int:
            if True:
                return x
            return 0
        """
    )
    assert changes(result, BRANCH) == [("if True", "if False")]


def test_conditional_expression_tests() -> None:
    result = mutants_of(
        """
        def f(x: int) -> int:
            return x if x > 0 else -x
        """
    )
    assert changes(result, BRANCH) == [
        ("x if x > 0 else -x", "x if True else -x"),
        ("x if x > 0 else -x", "x if False else -x"),
    ]


def test_boolean_operators_and_not() -> None:
    result = mutants_of(
        """
        def f(a: bool, b: bool, c: bool) -> bool:
            x = a and b and c
            y = a or b
            return not x
        """,
        BOOL,
    )
    assert changes(result, BOOLEAN) == [
        ("a and b and c", "a or b or c"),
        ("a or b", "a and b"),
        ("not x", "x"),
    ]


def test_return_variants_by_type() -> None:
    source = """
        def f(x: {t}) -> {t}:
            if x:
                return x
            return {zero}
    """
    ints = mutants_of(source.format(t="int", zero="0"), INT)
    assert changes(ints, RETURN) == [
        ("return x", "return 0"),
        ("return x", "return x + 1"),
        ("return 0", "return 0 + 1"),  # `return 0` is already the zero literal
    ]
    floats = mutants_of(source.format(t="float", zero="0.0"), REAL)
    assert changes(floats, RETURN) == [
        ("return x", "return 0.0"),
        ("return x", "return x + 1"),
        ("return 0.0", "return 0.0 + 1"),
    ]
    bools = mutants_of(source.format(t="bool", zero="False"), BOOL)
    assert changes(bools, RETURN) == [
        ("return x", "return not x"),
        ("return False", "return not False"),
    ]
    assert changes(mutants_of(source.format(t="str", zero="''"), STR), RETURN) == []
    lists = mutants_of(source.format(t="list[int]", zero="[]"), seq_of(INT))
    assert changes(lists, RETURN) == []


def test_return_sabotage_parenthesises_compound_values() -> None:
    result = mutants_of(
        """
        def f(a: int, b: int) -> int:
            return a if a > b else b
        """
    )
    assert ("return a if a > b else b", "return (a if a > b else b) + 1") in changes(result, RETURN)
    flags = mutants_of(
        """
        def g(a: bool, b: bool) -> bool:
            return a and b
        """,
        BOOL,
    )
    assert ("return a and b", "return not (a and b)") in changes(flags, RETURN)


def test_returns_of_nested_functions_are_not_return_sites() -> None:
    result = mutants_of(
        """
        def f(x: int) -> int:
            def g(y):
                return y
            h = lambda z: z
            return g(x) + h(x)
        """
    )
    assert changes(result, RETURN) == [
        ("return g(x) + h(x)", "return 0"),
        ("return g(x) + h(x)", "return g(x) + h(x) + 1"),
    ]


# ---------------------------------------------------------------------------
# What is never mutated
# ---------------------------------------------------------------------------


def test_docstring_decorators_defaults_and_annotations_are_untouched() -> None:
    source = '''
    @spec_meta(domain_bounds={"x": (0, 10)})
    @requires("x + 1 > 0")
    def f(x: int = 3, *, k: Annotated[int, 4] = 5) -> Annotated[int, 6]:
        """Doc: 1 + 2 < 3 and not 4."""
        y: Annotated[int, 7] = x

        @decorate(8)
        def inner(z: Annotated[int, 9] = 10) -> int:
            return z
        return y
    '''
    result = mutants_of(source)
    # Only the default of the nested function (evaluated in the body) holds an int site.
    assert changes(result, CONSTANT) == [("10", "11"), ("10", "9"), ("10", "0")]
    assert [m.line for m in result.mutants if m.operator is CONSTANT] == [9, 9, 9]
    for mutant in result.mutants:
        assert ast.get_docstring(mutant.tree) == "Doc: 1 + 2 < 3 and not 4."
        [annotated] = [n for n in ast.walk(mutant.tree) if isinstance(n, ast.AnnAssign)]
        assert ast.unparse(annotated.annotation) == "Annotated[int, 7]"
        [inner] = [
            n for n in ast.walk(mutant.tree) if isinstance(n, ast.FunctionDef) and n.name == "inner"
        ]
        assert [ast.unparse(d) for d in inner.decorator_list] == ["decorate(8)"]
        annotation = inner.args.args[0].annotation
        assert annotation is not None
        assert ast.unparse(annotation) == "Annotated[int, 9]"


def test_match_patterns_are_not_mutated() -> None:
    result = mutants_of(
        """
        def f(x: int) -> int:
            match x:
                case 1:
                    return 10
                case -2:
                    return 20
            return 0
        """
    )
    patterns = [
        ast.dump(case.pattern)
        for m in result.mutants
        for node in ast.walk(m.tree)
        if isinstance(node, ast.Match)
        for case in node.cases
    ]
    original = function(
        """
        def f(x: int) -> int:
            match x:
                case 1:
                    return 10
                case -2:
                    return 20
            return 0
        """
    )
    [match] = [n for n in ast.walk(original) if isinstance(n, ast.Match)]
    expected = [ast.dump(case.pattern) for case in match.cases]
    assert patterns == expected * len(result.mutants)


def test_a_function_without_sites_has_no_mutants() -> None:
    result = mutants_of(
        '''
        def f(s: str) -> str:
            """Nothing to mutate: 1 < 2."""
            return s
        ''',
        STR,
    )
    assert result.mutants == []
    assert result.total_candidates == 0


# ---------------------------------------------------------------------------
# Order, ids, selection, determinism, diffs
# ---------------------------------------------------------------------------

WITHDRAW = """
@requires("amount > 0")
def withdraw(balance: int, amount: int) -> int:
    if amount <= balance:
        return balance - amount
    return balance
"""


def test_withdraw_mutants_in_source_order() -> None:
    result = mutants_of(WITHDRAW)
    assert [(m.mutant_id, m.operator, m.description) for m in result.mutants] == [
        ("M001", BRANCH, "line 4: `if amount <= balance` -> `if True`"),
        ("M002", BRANCH, "line 4: `if amount <= balance` -> `if False`"),
        ("M003", RELATIONAL, "line 4: `amount <= balance` -> `amount < balance`"),
        ("M004", RETURN, "line 5: `return balance - amount` -> `return 0`"),
        ("M005", RETURN, "line 5: `return balance - amount` -> `return balance - amount + 1`"),
        ("M006", ARITHMETIC, "line 5: `balance - amount` -> `balance + amount`"),
        ("M007", RETURN, "line 6: `return balance` -> `return 0`"),
        ("M008", RETURN, "line 6: `return balance` -> `return balance + 1`"),
    ]
    assert result.total_candidates == 8
    assert result.original_source == ast.unparse(function(WITHDRAW))


def test_operators_order_by_their_own_position() -> None:
    result = mutants_of(
        """
        def f(a: int, b: int, c: int) -> int:
            return a + b - c
        """
    )
    # `+` (inside) comes before `-` (outside), though both expressions start at `a`.
    assert changes(result, ARITHMETIC) == [
        ("a + b", "a - b"),
        ("a + b", "a * b"),
        ("a + b - c", "a + b + c"),
    ]


def test_diff_is_a_unified_diff_with_one_line_of_context() -> None:
    result = mutants_of(WITHDRAW)
    relational = next(m for m in result.mutants if m.operator is RELATIONAL)
    assert relational.diff == "\n".join(
        [
            "--- original",
            "+++ mutant",
            "@@ -2,3 +2,3 @@",
            " def withdraw(balance: int, amount: int) -> int:",
            "-    if amount <= balance:",
            "+    if amount < balance:",
            "         return balance - amount",
        ]
    )
    assert "if amount < balance:" in relational.source


def test_generation_is_deterministic() -> None:
    first = mutants_of(WITHDRAW)
    second = mutants_of(WITHDRAW)
    assert [(m.mutant_id, m.description, m.source, m.diff, m.line) for m in first.mutants] == [
        (m.mutant_id, m.description, m.source, m.diff, m.line) for m in second.mutants
    ]
    assert [ast.dump(m.tree, include_attributes=True) for m in first.mutants] == [
        ast.dump(m.tree, include_attributes=True) for m in second.mutants
    ]


MANY = """
def f(a: int, b: int) -> int:
    if a < b and not a == 3:
        a = a + 1
    if b > a or a != 2:
        b = b - 4
    return a * b
"""


def test_max_mutants_selects_round_robin_over_families() -> None:
    everything = mutants_of(MANY, max_mutants=1000)
    total = everything.total_candidates
    assert total == len(everything.mutants) > 12
    families = [m.operator for m in everything.mutants]
    assert set(families) == set(SELECTION_ORDER)

    six = mutants_of(MANY, max_mutants=6)
    assert six.total_candidates == total
    # One of each family: the first of each family in source order.
    expected = {
        family: next(m.description for m in everything.mutants if m.operator is family)
        for family in SELECTION_ORDER
    }
    assert sorted(m.description for m in six.mutants) == sorted(expected.values())
    # Back in source order, renumbered.
    order = [m.description for m in everything.mutants]
    positions = [order.index(m.description) for m in six.mutants]
    assert positions == sorted(positions)
    assert [m.mutant_id for m in six.mutants] == [f"M00{i}" for i in range(1, 7)]

    eight = mutants_of(MANY, max_mutants=8)
    chosen = [m.operator for m in eight.mutants]
    # Second round starts with RELATIONAL, then ARITHMETIC.
    assert chosen.count(RELATIONAL) == 2
    assert chosen.count(ARITHMETIC) == 2
    for family in (CONSTANT, BRANCH, BOOLEAN, RETURN):
        assert chosen.count(family) == 1


def test_round_robin_skips_exhausted_families() -> None:
    everything = mutants_of(MANY, max_mutants=1000)
    boolean = sum(1 for m in everything.mutants if m.operator is BOOLEAN)
    limit = len(everything.mutants) - 1
    almost = mutants_of(MANY, max_mutants=limit)
    assert len(almost.mutants) == limit
    assert sum(1 for m in almost.mutants if m.operator is BOOLEAN) == boolean


def test_max_mutants_zero_and_negative() -> None:
    none = mutants_of(MANY, max_mutants=0)
    assert none.mutants == []
    assert none.total_candidates > 0
    with pytest.raises(ValueError, match="max_mutants"):
        generate_mutants(function(MANY), INT, max_mutants=-1)


def test_default_cap_is_fifty() -> None:
    lines = "\n".join(f"    x = x + {i}" for i in range(2, 40))
    result = mutants_of(f"def f(x: int) -> int:\n{lines}\n    return x\n")
    assert result.total_candidates > 50
    assert len(result.mutants) == 50
    assert result.mutants[-1].mutant_id == "M050"


def test_line_numbers_follow_the_input_tree() -> None:
    fn = function(WITHDRAW)
    ast.increment_lineno(fn, 100)
    result = generate_mutants(fn, INT)
    assert [m.line for m in result.mutants] == [104, 104, 104, 105, 105, 105, 106, 106]
    assert result.mutants[0].tree.lineno == fn.lineno


def test_descriptions_of_long_code_are_shortened() -> None:
    long_name = "a_very_long_parameter_name_that_goes_on"
    result = mutants_of(
        f"""
        def f({long_name}: int, b: int) -> int:
            return {long_name} + {long_name} + {long_name} + b
        """
    )
    for mutant in result.mutants:
        assert len(mutant.original) <= 80
        assert len(mutant.mutated) <= 80
    assert any(m.original.endswith("...") for m in result.mutants)


def test_examples_in_the_module_docstrings() -> None:
    failures, _ = doctest.testmod(mutants_module, optionflags=doctest.NORMALIZE_WHITESPACE)
    assert failures == 0


# ---------------------------------------------------------------------------
# Putting a mutant back into its module
# ---------------------------------------------------------------------------

MODULE = '''
"""A module with other code around the function."""
from custodes import ensures, requires

LIMIT = 10


def helper(x: int) -> int:
    return x + 100


@requires("amount > 0")
@ensures("result >= 0")
def withdraw(balance: int, amount: int = 1) -> int:
    """Withdraw if possible."""
    if amount <= balance:
        return balance - amount
    return balance


def after(y: int) -> int:
    return y * 2
'''


def module_function(tree: ast.Module, name: str) -> ast.FunctionDef:
    [fn] = [s for s in tree.body if isinstance(s, ast.FunctionDef) and s.name == name]
    return fn


def test_mutant_module_source_replaces_only_the_function_body() -> None:
    original = ast.parse(MODULE)
    fn = module_function(original, "withdraw")
    result = generate_mutants(fn, INT)
    relational = next(m for m in result.mutants if m.operator is RELATIONAL)
    text = mutant_module_source(MODULE, "withdraw", relational)
    mutated = ast.parse(text)
    assert len(mutated.body) == len(original.body)
    for before, after in zip(original.body, mutated.body, strict=True):
        if isinstance(before, ast.FunctionDef) and before.name == "withdraw":
            assert isinstance(after, ast.FunctionDef)
            assert ast.dump(ast.Module(after.decorator_list, [])) == ast.dump(
                ast.Module(before.decorator_list, [])
            )
            assert ast.dump(after.args) == ast.dump(before.args)
            assert ast.dump(ast.Module(after.body, [])) == ast.dump(
                ast.Module(relational.tree.body, [])
            )
        else:
            assert ast.dump(after) == ast.dump(before)
    assert "@requires('amount > 0')" in text
    assert "if amount < balance:" in text
    assert "def helper(x: int) -> int:\n    return x + 100" in text


def test_mutant_module_source_uses_the_last_definition() -> None:
    source = "def f(x: int) -> int:\n    return 0\n\ndef f(x: int) -> int:\n    return x + 1\n"
    tree = ast.parse(source)
    last = tree.body[1]
    assert isinstance(last, ast.FunctionDef)
    mutant = generate_mutants(last, INT).mutants[0]
    text = mutant_module_source(source, "f", mutant)
    first, second = ast.parse(text).body
    assert ast.unparse(first) == "def f(x: int) -> int:\n    return 0"
    assert ast.unparse(second) == mutant.source


def test_mutant_module_source_requires_the_function() -> None:
    mutant = generate_mutants(function(WITHDRAW), INT).mutants[0]
    with pytest.raises(ValueError, match="no module-level function `withdraw`"):
        mutant_module_source("def other(): pass\n", "withdraw", mutant)
    with pytest.raises(SyntaxError):
        mutant_module_source("def (:\n", "withdraw", mutant)


def test_mutant_rebinding_source_appends_the_mutant_after_the_unchanged_module() -> None:
    original = ast.parse(MODULE)
    fn = module_function(original, "withdraw")
    relational = next(m for m in generate_mutants(fn, INT).mutants if m.operator is RELATIONAL)
    text = mutant_rebinding_source(MODULE, "withdraw", relational)
    rebound = ast.parse(text)
    # Everything the module had, unchanged, then the mutant with the original header.
    assert len(rebound.body) == len(original.body) + 1
    for before, after in zip(original.body, rebound.body, strict=False):
        assert ast.dump(after) == ast.dump(before)
    last = rebound.body[-1]
    assert isinstance(last, ast.FunctionDef)
    assert last.name == "withdraw"
    assert ast.dump(ast.Module(last.decorator_list, [])) == ast.dump(
        ast.Module(fn.decorator_list, [])
    )
    assert ast.dump(last.args) == ast.dump(fn.args)
    assert ast.dump(ast.Module(last.body, [])) == ast.dump(ast.Module(relational.tree.body, []))


def test_mutant_rebinding_source_requires_the_function() -> None:
    mutant = generate_mutants(function(WITHDRAW), INT).mutants[0]
    with pytest.raises(ValueError, match="no module-level function `withdraw`"):
        mutant_rebinding_source("def other(): pass\n", "withdraw", mutant)
    with pytest.raises(SyntaxError):
        mutant_rebinding_source("def (:\n", "withdraw", mutant)
