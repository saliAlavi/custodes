"""Which ``def`` bodies :func:`custodes.api.score_sources` treats as stubs.

``score_sources`` takes the reference implementation from the gold source's
``def``.  If that ``def`` is a stub, it uses the candidate's ``def`` instead.  A
stub is a body that, after an optional docstring, has only ``...``, ``pass`` or
``raise NotImplementedError`` (ARCHITECTURE.md §4.7, the ``score_sources``
docstring).  When both ``def`` s are stubs there is no reference and scoring
raises.

The tests below use the two outcomes that come before any engine runs:

* both ``def`` s are stubs: :class:`~custodes.errors.CustodesError` ("both stubs");
* the gold is a stub and the candidate is implemented but has another signature:
  ``SIGNATURE_MISMATCH`` with reward 0.0.

So each case is cheap and its verdict does not depend on Z3.
"""

from __future__ import annotations

import pytest

from custodes.api import score_sources
from custodes.errors import CustodesError

CONTRACT = """\
from custodes import ensures, requires


@requires("{p} >= 0")
@requires("amount > 0")
@ensures("result >= 0")
@ensures("implies(amount <= {p}, result == {p} - amount)")
@ensures("implies(amount > {p}, result == {p})")
def withdraw({p}: int, amount: int) -> int:
"""
"""The withdraw contract, parameterised by the name of its first parameter."""

STUB_BODIES = {
    "ellipsis": ["..."],
    "pass": ["pass"],
    "docstring only": ['"""Not written yet."""'],
    "docstring then ellipsis": ['"""Not written yet."""', "..."],
    "docstring then pass": ['"""Not written yet."""', "pass"],
    "raise the class": ["raise NotImplementedError"],
    "raise an instance": ['raise NotImplementedError("later")'],
    "docstring then raise": ['"""Not written yet."""', "raise NotImplementedError()"],
    "several placeholders": ["pass", "..."],
}
"""Bodies that are stubs: an optional docstring, then only placeholders."""

IMPLEMENTED_BODIES = {
    "return": ["return {p}"],
    "docstring then return": ['"""Refuse every withdrawal."""', "return {p}"],
    "placeholder then return": ["pass", "return {p}"],
    "raise another error": ['raise ValueError("refused")'],
    "full implementation": ["if amount <= {p}:", "    return {p} - amount", "return {p}"],
}
"""Bodies that are implementations, even ones that are wrong or always raise."""


def source(body: list[str], *, param: str = "balance") -> str:
    """A module with the withdraw contract on a ``def`` whose body is ``body``."""
    lines = [f"    {line.format(p=param)}" for line in body]
    return CONTRACT.format(p=param) + "\n".join(lines) + "\n"


@pytest.mark.parametrize("body", STUB_BODIES.values(), ids=STUB_BODIES.keys())
def test_a_stub_gold_and_a_stub_candidate_have_no_reference(body: list[str]) -> None:
    ellipsis_stub = source(["..."])
    with pytest.raises(CustodesError, match="both stubs"):  # the gold is the stub under test
        score_sources(ellipsis_stub, source(body), "withdraw")
    with pytest.raises(CustodesError, match="both stubs"):  # the candidate is
        score_sources(source(body, param="funds"), ellipsis_stub, "withdraw")


@pytest.mark.parametrize("body", IMPLEMENTED_BODIES.values(), ids=IMPLEMENTED_BODIES.keys())
def test_an_implemented_candidate_is_the_reference_for_a_stub_gold(body: list[str]) -> None:
    # The candidate's def is used, so its signature must match the gold's; it does not.
    reward = score_sources(source(body, param="funds"), source(["..."]), "withdraw")
    assert reward.gate_failure == "SIGNATURE_MISMATCH"
    assert reward.total_reward == 0.0
    assert reward.validity_gate_passed is False
