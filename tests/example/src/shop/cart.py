from decimal import Decimal


def total(prices: list[Decimal]) -> Decimal:
    return sum(prices, Decimal("0"))


def legacy_discount(price: float) -> float:
    return price * 0.9
