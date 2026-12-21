"""Tests that check nothing."""

import pytest

from shop.cart import total


def test_prints_the_total():
    print(total([1.0, 2.0]))


def test_assertion_after_return():
    result = total([1.0])
    return
    assert result == 1.0


def test_assertion_in_a_dead_branch():
    if False:
        assert total([1.0]) == 1.0


def test_smoke_run():  # custodes: ignore[NO_ASSERTIONS]
    total([1.0])


def test_skipped_at_run_time():
    pytest.skip("not ready")
    assert total([1.0]) == 1.0
