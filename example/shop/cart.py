"""Amounts in a cart."""

from .money import cents


def subtotal(items):
    return cents(sum(items))
