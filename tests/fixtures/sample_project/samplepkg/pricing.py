"""가격 계산."""

from dataclasses import dataclass
from typing import TypeVar

T = TypeVar("T")
Money = int | float
CURRENCY = "KRW"
VIP_DISCOUNT_RATE = 0.15
FREE_SHIPPING_THRESHOLD = 50_000
SHIPPING_TABLE = {"seoul": 3000, "jeju": 6000}
round_won = lambda x: int(x)  # noqa: E731
_cache: dict[str, int] = {}


def apply_discount(price: int, rate: float = 0.1) -> int:
    """할인을 적용한다.

    Raises:
        ValueError: 가격이 음수일 때
    """
    if price < 0:
        raise ValueError("price must not be negative")
    discounted_amount = price * (1 - rate)
    return int(discounted_amount)


def shipping_fee(total: int, region: str = "seoul") -> int:
    """배송비를 계산한다."""
    if total >= FREE_SHIPPING_THRESHOLD and region != "jeju":
        return 0
    elif region in SHIPPING_TABLE:
        return SHIPPING_TABLE[region]
    return 3000


def _internal_helper(x: int) -> int:
    return x * 2


@dataclass
class Item:
    """장바구니 상품."""

    name: str
    price: int
    qty: int = 1


class Cart:
    """장바구니."""

    MAX_ITEMS = 100
    owner_type: str = "guest"

    def __init__(self, items: list[Item] | None = None) -> None:
        self.items = list(items or [])

    def total(self) -> int:
        """수량을 반영한 합계."""
        return sum(item.price * item.qty for item in self.items if item.qty > 0)

    async def refresh(self) -> None:
        """가격을 새로 고친다."""
        for item in self.items:
            try:
                item.price = await fetch_price(item.name)
            except KeyError:
                continue

    def _recalc(self) -> None:
        self.items = [i for i in self.items if i.qty]

    @property
    def average_price(self) -> float:
        """평균 단가."""
        count_of_items_in_cart = len(self.items)
        return self.total() / count_of_items_in_cart


class _PrivateThing:
    def method(self) -> None:
        print("hidden")


async def fetch_price(name: str) -> int:
    """가격 조회."""

    def nested(n: str) -> int:
        return len(n) if n else 0

    return nested(name)


if __name__ == "__main__":
    print(apply_discount(1000))
