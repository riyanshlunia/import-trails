from decimal import Decimal

from shop.checkout import total


def test_checkout():
    assert total([5, 5]) == Decimal("10.80")
