"""练手用的示例项目：一个很小的结算模块，带测试，还留了一个真毛病，刚装好就能看 AI 干活。"""

from __future__ import annotations

NAME = "示例项目：小商店结算"

# 毛病：README 说“满 100 减 20”，代码写成了超过 100 才减；现有测试恰好没测到正好 100 元，所以是全过的
FILES = {
    "README.md": """# 小商店结算

练手用的示例项目，随便改，改坏了也没关系。

## 规则

- 满 100 元减 20 元，正好 100 元也减。
- 会员在满减之后再打 95 折。
- 金额一律用整数分，不用小数。

## 跑测试

```
python -m pytest
```
""",
    "shop/__init__.py": "",
    "shop/pricing.py": '''"""结算金额计算。金额单位都是分。"""

FULL_REDUCTION_AT = 100_00
FULL_REDUCTION = 20_00
MEMBER_PERCENT = 95


def subtotal(items: list[tuple[int, int]]) -> int:
    """items 是 (单价, 数量) 的列表。"""
    return sum(price * count for price, count in items)


def payable(items: list[tuple[int, int]], member: bool = False) -> int:
    """应付金额：先满减，再打会员折扣。"""
    total = subtotal(items)
    if total > FULL_REDUCTION_AT:
        total -= FULL_REDUCTION
    if member:
        total = total * MEMBER_PERCENT // 100
    return total
''',
    "shop/cart.py": '''"""购物车。"""

from shop.pricing import payable


class Cart:
    def __init__(self) -> None:
        self._items: dict[str, tuple[int, int]] = {}

    def add(self, name: str, price: int, count: int = 1) -> None:
        if price < 0 or count <= 0:
            raise ValueError("单价不能是负数，数量要大于 0")
        old = self._items.get(name, (price, 0))[1]
        self._items[name] = (price, old + count)

    def remove(self, name: str) -> None:
        self._items.pop(name, None)

    def checkout(self, member: bool = False) -> int:
        return payable(list(self._items.values()), member)
''',
    "tests/test_pricing.py": '''from shop.cart import Cart
from shop.pricing import payable


def test_no_reduction_below_100():
    assert payable([(30_00, 2)]) == 60_00


def test_reduction_above_100():
    assert payable([(60_00, 2)]) == 100_00


def test_member_discount_after_reduction():
    assert payable([(60_00, 2)], member=True) == 95_00


def test_cart_adds_same_item():
    cart = Cart()
    cart.add("苹果", 5_00, 2)
    cart.add("苹果", 5_00)
    assert cart.checkout() == 15_00
''',
    "conftest.py": "",
    "requirements.txt": "pytest\n",
}

# 建好后预先填在“新任务”里，用户点“开始”就行
FIRST_TASK = {
    "title": "正好满 100 元时没有减 20",
    "goal": "README 写的是满 100 元减 20 元，正好 100 元也减。但现在买正好 100 元的东西，应付还是 100 元，应该是 80 元。"
            "请找到原因修好，并补一个测试，防止以后再出现。",
}
