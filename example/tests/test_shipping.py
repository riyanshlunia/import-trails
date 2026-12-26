from shop.shipping import free_shipping


def test_threshold():
    assert free_shipping(5) and not free_shipping(4)
