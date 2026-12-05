from samplepkg.pricing import apply_discount


def test_apply_discount() -> None:
    assert apply_discount(1000, 0.1) == 900
