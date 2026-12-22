from decimal import Decimal

import pytest

from withings_scale_sync.units import decode_withings_value, format_weight, kg_to_lb, lb_to_kg


@pytest.mark.parametrize(
    ("value", "unit", "expected"),
    [
        (75750, -3, Decimal("75.750")),
        (7575, -2, Decimal("75.75")),
        (76, 0, Decimal("76")),
        (8, 1, Decimal("80")),
        (21345, -3, Decimal("21.345")),
        (0, -3, Decimal("0")),
    ],
)
def test_decode_withings_value(value: int, unit: int, expected: Decimal) -> None:
    assert decode_withings_value(value, unit) == expected


def test_decode_is_exact_where_float_arithmetic_is_not() -> None:
    assert 60032 * 10**-3 != 60.032  # the float drift the design warns about
    assert float(decode_withings_value(60032, -3)) == 60.032


def test_kg_to_lb() -> None:
    assert kg_to_lb(75.75) == pytest.approx(167.0, abs=0.01)
    assert kg_to_lb(0) == 0


def test_lb_to_kg() -> None:
    assert lb_to_kg(167.0) == pytest.approx(75.75, abs=0.01)


@pytest.mark.parametrize("kg", [30.0, 75.75, 123.456, 300.0])
def test_round_trip(kg: float) -> None:
    assert lb_to_kg(kg_to_lb(kg)) == pytest.approx(kg, abs=1e-9)


def test_format_weight_shows_both_units() -> None:
    assert format_weight(75.75) == "75.75kg (167.0lb)"
