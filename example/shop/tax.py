from decimal import Decimal

from .money import cents


def tax(amount):
    return cents(amount * Decimal("0.08"))
