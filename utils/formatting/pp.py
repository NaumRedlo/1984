from decimal import Decimal, ROUND_HALF_UP


def round_pp(value: int | float | str) -> int:
    return int(Decimal(str(value)).to_integral_value(rounding=ROUND_HALF_UP))
