from .cart import subtotal
from .tax import tax


def total(items):
    amount = subtotal(items)
    return amount + tax(amount)
