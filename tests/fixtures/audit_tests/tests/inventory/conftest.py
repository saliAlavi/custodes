import pytest

from shop import Stock


@pytest.fixture
def stock():
    return Stock(5)
