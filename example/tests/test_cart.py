from shop.cart import subtotal


def test_cart():
    assert subtotal([2, 3]) == 5
