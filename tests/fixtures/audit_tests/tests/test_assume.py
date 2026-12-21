"""Hypothesis tests whose assumptions reject every input."""

from hypothesis import assume, given
from hypothesis import strategies as st


@given(st.integers())
def test_assume_false(x):
    assume(False)
    assert int(str(x)) == x


@given(st.integers())
def test_contradictory_assumptions(x):
    assume(x > 10)
    assume(x < 5)
    assert int(str(x)) == x


@given(st.integers(min_value=0, max_value=10))
def test_assumption_outside_the_strategy(n):
    assume(n > 20)
    assert int(str(n)) == n


@given(st.integers())
def test_reasonable_assumption(x):
    assume(x != 0)
    assert (x * 2) // x == 2
