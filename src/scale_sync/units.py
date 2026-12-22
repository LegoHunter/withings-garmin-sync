"""Unit conversions and Withings value decoding."""

from decimal import Decimal

LB_PER_KG = Decimal("2.2046226218")


def decode_withings_value(value: int, unit: int) -> Decimal:
    """Decode a Withings measure, which is encoded as ``value * 10**unit``.

    Uses ``Decimal`` so that, for example, ``75750`` with unit ``-3`` is exactly ``75.750``.
    """
    return Decimal(value).scaleb(unit)


def kg_to_lb(kg: float) -> float:
    return float(Decimal(str(kg)) * LB_PER_KG)


def lb_to_kg(lb: float) -> float:
    return float(Decimal(str(lb)) / LB_PER_KG)


def format_weight(kg: float) -> str:
    """Render a weight in both units for logs, e.g. ``75.75kg (167.0lb)``."""
    return f"{kg:.2f}kg ({kg_to_lb(kg):.1f}lb)"
