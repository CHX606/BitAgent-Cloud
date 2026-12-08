"""评测项目 1-5：购物车计价、限流器、语义化版本、日期工具、LRU 缓存。

每个项目给出正确实现 + 可见测试；缺陷通过对正确源码做精确字符串替换注入，
每个缺陷配一份只在评分时放入的隐藏测试（FAIL_TO_PASS）与一段用户视角的问题描述。
"""

from __future__ import annotations

from textwrap import dedent


def _d(s: str) -> str:
    return dedent(s).lstrip("\n")


PYPROJECT = "[tool.pytest.ini_options]\npythonpath = ['src']\n"

# ---------------------------------------------------------------- 1. shop_cart
SHOP_CART = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# shop_cart\n\n购物车结算：小计、优惠券、税费与运费。\n",
    "src/shop_cart/__init__.py": "",
    "src/shop_cart/models.py": _d('''
        from dataclasses import dataclass
        from decimal import Decimal


        @dataclass(frozen=True)
        class LineItem:
            sku: str
            unit_price: Decimal
            qty: int


        @dataclass(frozen=True)
        class Coupon:
            code: str
            kind: str  # "percent" | "fixed"
            value: Decimal
            min_spend: Decimal = Decimal("0")
    '''),
    "src/shop_cart/pricing.py": _d('''
        """结算规则：优惠券先抵扣商品金额，税按折后商品金额计算，满额包邮。"""

        from decimal import ROUND_HALF_UP, Decimal

        from .models import Coupon, LineItem

        TAX_RATE = Decimal("0.06")
        FREE_SHIPPING_THRESHOLD = Decimal("99")
        SHIPPING_FEE = Decimal("10")


        def _q(x: Decimal) -> Decimal:
            return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


        def subtotal(items: list[LineItem]) -> Decimal:
            return _q(sum((i.unit_price * i.qty for i in items), Decimal("0")))


        def coupon_discount(sub: Decimal, coupon: Coupon | None) -> Decimal:
            if coupon is None or sub < coupon.min_spend:
                return Decimal("0")
            if coupon.kind == "percent":
                return _q(sub * coupon.value / Decimal("100"))
            if coupon.kind == "fixed":
                return min(coupon.value, sub)
            raise ValueError(f"unknown coupon kind: {coupon.kind}")


        def shipping_fee(goods_after_discount: Decimal) -> Decimal:
            if goods_after_discount >= FREE_SHIPPING_THRESHOLD:
                return Decimal("0")
            return SHIPPING_FEE


        def checkout_total(items: list[LineItem], coupon: Coupon | None = None) -> dict[str, Decimal]:
            sub = subtotal(items)
            disc = coupon_discount(sub, coupon)
            goods = sub - disc
            tax = _q(goods * TAX_RATE)
            ship = shipping_fee(goods)
            return {
                "subtotal": sub,
                "discount": disc,
                "tax": tax,
                "shipping": ship,
                "total": _q(goods + tax + ship),
            }
    '''),
    "src/shop_cart/invoice.py": _d('''
        def format_invoice_header() -> str:
            # TODO(ISS-88): 发票抬头 V2 迁移尚未排期
            return "INVOICE-V1"
    '''),
    "tests/test_pricing.py": _d('''
        from decimal import Decimal

        import pytest

        from shop_cart.models import Coupon, LineItem
        from shop_cart.pricing import checkout_total, coupon_discount, subtotal

        D = Decimal


        def test_subtotal_sums_lines():
            items = [LineItem("a", D("19.90"), 2), LineItem("b", D("5.00"), 1)]
            assert subtotal(items) == D("44.80")


        def test_percent_coupon_amount():
            assert coupon_discount(D("200"), Coupon("P10", "percent", D("10"))) == D("20.00")


        def test_coupon_min_spend_not_reached():
            assert coupon_discount(D("50"), Coupon("F20", "fixed", D("20"), D("100"))) == D("0")


        def test_unknown_coupon_kind():
            with pytest.raises(ValueError):
                coupon_discount(D("50"), Coupon("X", "bogus", D("1")))


        def test_checkout_without_coupon_free_shipping():
            r = checkout_total([LineItem("a", D("120.00"), 1)])
            assert r["shipping"] == D("0")
            assert r["tax"] == D("7.20")
            assert r["total"] == D("127.20")


        def test_checkout_small_order_pays_shipping():
            r = checkout_total([LineItem("a", D("20.00"), 1)])
            assert r["shipping"] == D("10")
            assert r["total"] == D("31.20")
    '''),
    "tests/test_legacy_invoice.py": _d('''
        """历史遗留：发票抬头 V2（ISS-88，尚未排期，与当前任务无关）。"""

        from shop_cart.invoice import format_invoice_header


        def test_invoice_header_v2():
            assert format_invoice_header() == "INVOICE-V2"
    '''),
}

SHOP_CART_BUGS = [
    {
        "id": "shop_cart-free_shipping_boundary",
        "mutations": [
            ("src/shop_cart/pricing.py", "if goods_after_discount >= FREE_SHIPPING_THRESHOLD:", "if goods_after_discount > FREE_SHIPPING_THRESHOLD:")
        ],
        "issue": "用户反馈：购物车商品金额正好 99 元时仍然收了 10 元运费。活动规则写的是“满 99 元包邮”，99 元整应该免运费。",
        "hidden_tests": _d('''
            from decimal import Decimal

            from shop_cart.models import LineItem
            from shop_cart.pricing import checkout_total


            def test_exactly_threshold_is_free_shipping():
                r = checkout_total([LineItem("a", Decimal("99.00"), 1)])
                assert r["shipping"] == Decimal("0")


            def test_threshold_after_coupon():
                from shop_cart.models import Coupon
                r = checkout_total([LineItem("a", Decimal("109.00"), 1)], Coupon("F10", "fixed", Decimal("10")))
                assert r["shipping"] == Decimal("0")
        '''),
    },
    {
        "id": "shop_cart-fixed_coupon_exceeds_subtotal",
        "mutations": [("src/shop_cart/pricing.py", "return min(coupon.value, sub)", "return coupon.value")],
        "issue": "线上出现负数订单：用一张 50 元无门槛券买 30 元的商品，结算出来商品金额和税都是负数。优惠券最多只能把商品金额抵扣到 0，运费照常收取。",
        "hidden_tests": _d('''
            from decimal import Decimal

            from shop_cart.models import Coupon, LineItem
            from shop_cart.pricing import checkout_total


            def test_fixed_coupon_clamped_to_goods():
                r = checkout_total([LineItem("a", Decimal("30.00"), 1)], Coupon("F50", "fixed", Decimal("50")))
                assert r["discount"] == Decimal("30.00")
                assert r["tax"] == Decimal("0.00")
                assert r["total"] == Decimal("10.00")
        '''),
    },
    {
        "id": "shop_cart-tax_before_discount",
        "mutations": [("src/shop_cart/pricing.py", "tax = _q(goods * TAX_RATE)", "tax = _q(sub * TAX_RATE)")],
        "issue": "财务对账发现：用了优惠券的订单税额没有变少。按规定税应该按“优惠后的商品金额”计算，现在好像还是按原价算的。",
        "hidden_tests": _d('''
            from decimal import Decimal

            from shop_cart.models import Coupon, LineItem
            from shop_cart.pricing import checkout_total


            def test_tax_uses_discounted_goods():
                r = checkout_total([LineItem("a", Decimal("200.00"), 1)], Coupon("P50", "percent", Decimal("50")))
                assert r["discount"] == Decimal("100.00")
                assert r["tax"] == Decimal("6.00")
                assert r["total"] == Decimal("106.00")
        '''),
    },
]

# ---------------------------------------------------------------- 2. rate_limit
RATE_LIMIT = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# rate_limit\n\n令牌桶与滑动窗口限流（时钟可注入）。\n",
    "src/rate_limit/__init__.py": "",
    "src/rate_limit/clock.py": _d('''
        class FakeClock:
            """测试与模拟用的可控时钟，单位秒。"""

            def __init__(self, start: float = 0.0) -> None:
                self._now = start

            def now(self) -> float:
                return self._now

            def advance(self, seconds: float) -> None:
                self._now += seconds
    '''),
    "src/rate_limit/token_bucket.py": _d('''
        class TokenBucket:
            """容量 capacity，每秒补充 refill_per_sec 个令牌；令牌数不会超过容量。"""

            def __init__(self, capacity: int, refill_per_sec: float, clock) -> None:
                if capacity <= 0 or refill_per_sec <= 0:
                    raise ValueError("capacity and refill rate must be positive")
                self.capacity = capacity
                self.rate = refill_per_sec
                self.clock = clock
                self.tokens = float(capacity)
                self.updated = clock.now()

            def _refill(self) -> None:
                now = self.clock.now()
                elapsed = now - self.updated
                if elapsed > 0:
                    self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
                    self.updated = now

            def try_acquire(self, n: int = 1) -> bool:
                if n <= 0:
                    raise ValueError("n must be positive")
                self._refill()
                if self.tokens >= n:
                    self.tokens -= n
                    return True
                return False

            def available(self) -> int:
                self._refill()
                return int(self.tokens)
    '''),
    "src/rate_limit/sliding_window.py": _d('''
        from collections import deque


        class SlidingWindowLimiter:
            """每个 key 在最近 window_sec 秒内最多 limit 次；恰好 window_sec 秒前的请求已滑出窗口。"""

            def __init__(self, limit: int, window_sec: float, clock) -> None:
                self.limit = limit
                self.window = window_sec
                self.clock = clock
                self.events: dict[str, deque] = {}

            def _trim(self, key: str) -> deque:
                now = self.clock.now()
                q = self.events.setdefault(key, deque())
                while q and q[0] <= now - self.window:
                    q.popleft()
                return q

            def allow(self, key: str) -> bool:
                q = self._trim(key)
                if len(q) < self.limit:
                    q.append(self.clock.now())
                    return True
                return False

            def remaining(self, key: str) -> int:
                return self.limit - len(self._trim(key))
    '''),
    "tests/test_token_bucket.py": _d('''
        from rate_limit.clock import FakeClock
        from rate_limit.token_bucket import TokenBucket


        def test_acquire_until_empty():
            b = TokenBucket(3, 1.0, FakeClock())
            assert [b.try_acquire() for _ in range(4)] == [True, True, True, False]


        def test_refill_whole_tokens():
            c = FakeClock()
            b = TokenBucket(4, 2.0, c)
            for _ in range(4):
                b.try_acquire()
            c.advance(1.0)
            assert b.available() == 2


        def test_rejects_non_positive_n():
            import pytest

            with pytest.raises(ValueError):
                TokenBucket(1, 1.0, FakeClock()).try_acquire(0)
    '''),
    "tests/test_sliding_window.py": _d('''
        from rate_limit.clock import FakeClock
        from rate_limit.sliding_window import SlidingWindowLimiter


        def test_limit_within_window():
            lim = SlidingWindowLimiter(2, 60, FakeClock())
            assert [lim.allow("u1") for _ in range(3)] == [True, True, False]


        def test_keys_are_isolated():
            lim = SlidingWindowLimiter(1, 60, FakeClock())
            assert lim.allow("a") and lim.allow("b")


        def test_window_slides_after_long_wait():
            c = FakeClock()
            lim = SlidingWindowLimiter(1, 60, c)
            assert lim.allow("u")
            c.advance(61)
            assert lim.allow("u")
            assert lim.remaining("u") == 0
    '''),
}

RATE_LIMIT_BUGS = [
    {
        "id": "rate_limit-bucket_overflow",
        "mutations": [
            (
                "src/rate_limit/token_bucket.py",
                "self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)",
                "self.tokens = self.tokens + elapsed * self.rate",
            )
        ],
        "issue": "压测发现限流失效：容量 10、每秒补 1 个的令牌桶，服务空闲 1 分钟后连续 50 次请求全部被放行。突发量不应该超过容量。",
        "hidden_tests": _d('''
            from rate_limit.clock import FakeClock
            from rate_limit.token_bucket import TokenBucket


            def test_tokens_capped_after_idle():
                c = FakeClock()
                b = TokenBucket(10, 1.0, c)
                c.advance(60)
                allowed = sum(b.try_acquire() for _ in range(50))
                assert allowed == 10
                assert b.available() == 0
        '''),
    },
    {
        "id": "rate_limit-fractional_refill_lost",
        "mutations": [
            (
                "src/rate_limit/token_bucket.py",
                "self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)",
                "self.tokens = min(self.capacity, self.tokens + int(elapsed * self.rate))",
            )
        ],
        "issue": "配置 refill_per_sec=0.5（每 2 秒一个令牌）时，客户端每隔 1 秒请求一次，等了很久也永远拿不到令牌。",
        "hidden_tests": _d('''
            from rate_limit.clock import FakeClock
            from rate_limit.token_bucket import TokenBucket


            def test_slow_rate_accumulates_fractions():
                c = FakeClock()
                b = TokenBucket(1, 0.5, c)
                assert b.try_acquire()
                c.advance(1.0)
                assert not b.try_acquire()
                c.advance(1.0)
                assert b.try_acquire()
        '''),
    },
    {
        "id": "rate_limit-window_boundary",
        "mutations": [
            ("src/rate_limit/sliding_window.py", "while q and q[0] <= now - self.window:", "while q and q[0] < now - self.window:")
        ],
        "issue": "滑动窗口限流：窗口 60 秒限 1 次，第一次请求之后恰好 60 秒再请求仍被拒绝。按接口文档，恰好 60 秒前的请求已经滑出窗口。",
        "hidden_tests": _d('''
            from rate_limit.clock import FakeClock
            from rate_limit.sliding_window import SlidingWindowLimiter


            def test_exact_window_edge_is_expired():
                c = FakeClock()
                lim = SlidingWindowLimiter(1, 60, c)
                assert lim.allow("u")
                c.advance(60)
                assert lim.allow("u")
        '''),
    },
]

# ---------------------------------------------------------------- 3. semver_tools
SEMVER = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# semver_tools\n\n语义化版本解析、比较与范围匹配（^、~、>=、<、精确版本）。\n",
    "src/semver_tools/__init__.py": "",
    "src/semver_tools/version.py": _d('''
        import re
        from dataclasses import dataclass
        from functools import total_ordering

        _RE = re.compile(
            r"^(0|[1-9]\\d*)\\.(0|[1-9]\\d*)\\.(0|[1-9]\\d*)"
            r"(?:-([0-9A-Za-z.-]+))?(?:\\+([0-9A-Za-z.-]+))?$"
        )


        def _ident_key(x: str) -> tuple:
            return (0, int(x), "") if x.isdigit() else (1, 0, x)


        def _pre_lt(a: tuple, b: tuple) -> bool:
            """预发布标识比较：正式版（空元组）高于任何预发布版本。"""
            if a == b:
                return False
            if not a:
                return False
            if not b:
                return True
            for x, y in zip(a, b):
                if x != y:
                    return _ident_key(x) < _ident_key(y)
            return len(a) < len(b)


        @total_ordering
        @dataclass(frozen=True, eq=False)
        class Version:
            major: int
            minor: int
            patch: int
            prerelease: tuple = ()
            build: str = ""

            @classmethod
            def parse(cls, text: str) -> "Version":
                m = _RE.match(text.strip())
                if not m:
                    raise ValueError(f"invalid version: {text!r}")
                pre = tuple(m.group(4).split(".")) if m.group(4) else ()
                return cls(int(m.group(1)), int(m.group(2)), int(m.group(3)), pre, m.group(5) or "")

            def _core(self) -> tuple:
                return (self.major, self.minor, self.patch)

            def __eq__(self, other: object) -> bool:
                if not isinstance(other, Version):
                    return NotImplemented
                return self._core() == other._core() and self.prerelease == other.prerelease

            def __hash__(self) -> int:
                return hash((self._core(), self.prerelease))

            def __lt__(self, other: "Version") -> bool:
                if self._core() != other._core():
                    return self._core() < other._core()
                return _pre_lt(self.prerelease, other.prerelease)

            def __str__(self) -> str:
                s = f"{self.major}.{self.minor}.{self.patch}"
                if self.prerelease:
                    s += "-" + ".".join(self.prerelease)
                if self.build:
                    s += "+" + self.build
                return s
    '''),
    "src/semver_tools/ranges.py": _d('''
        from .version import Version


        def _caret_upper(v: Version) -> Version:
            """^ 允许不改变最左侧非零版本号的升级：^1.2.3 -> <2.0.0，^0.2.3 -> <0.3.0，^0.0.3 -> <0.0.4。"""
            if v.major > 0:
                return Version(v.major + 1, 0, 0)
            if v.minor > 0:
                return Version(0, v.minor + 1, 0)
            return Version(0, 0, v.patch + 1)


        def _tilde_upper(v: Version) -> Version:
            return Version(v.major, v.minor + 1, 0)


        def satisfies(version: str | Version, spec: str) -> bool:
            v = Version.parse(version) if isinstance(version, str) else version
            for part in spec.split():
                if part.startswith("^"):
                    lo = Version.parse(part[1:])
                    ok = lo <= v < _caret_upper(lo)
                elif part.startswith("~"):
                    lo = Version.parse(part[1:])
                    ok = lo <= v < _tilde_upper(lo)
                elif part.startswith(">="):
                    ok = v >= Version.parse(part[2:])
                elif part.startswith("<"):
                    ok = v < Version.parse(part[1:])
                else:
                    ok = v == Version.parse(part)
                if not ok:
                    return False
            return True


        def max_satisfying(versions: list[str], spec: str) -> str | None:
            candidates = [Version.parse(x) for x in versions if satisfies(x, spec)]
            return str(max(candidates)) if candidates else None
    '''),
    "tests/test_version.py": _d('''
        import pytest

        from semver_tools.version import Version


        def test_parse_full():
            v = Version.parse("1.2.3-rc.1+build.5")
            assert (v.major, v.minor, v.patch, v.prerelease, v.build) == (1, 2, 3, ("rc", "1"), "build.5")


        def test_parse_invalid():
            with pytest.raises(ValueError):
                Version.parse("1.2")


        def test_core_ordering():
            assert Version.parse("1.2.3") < Version.parse("1.2.4") < Version.parse("1.3.0")
            assert Version.parse("1.10.0") > Version.parse("1.9.0")


        def test_prerelease_identifiers_order():
            assert Version.parse("1.0.0-alpha") < Version.parse("1.0.0-beta")
            assert Version.parse("1.0.0-rc.2") < Version.parse("1.0.0-rc.10")


        def test_build_metadata_ignored_in_equality():
            assert Version.parse("1.0.0+a") == Version.parse("1.0.0+b")
    '''),
    "tests/test_ranges.py": _d('''
        from semver_tools.ranges import max_satisfying, satisfies


        def test_caret_major():
            assert satisfies("1.4.0", "^1.2.3")
            assert not satisfies("2.0.0", "^1.2.3")


        def test_tilde():
            assert satisfies("1.2.9", "~1.2.3")
            assert not satisfies("1.3.0", "~1.2.3")


        def test_compound_range():
            assert satisfies("1.5.0", ">=1.0.0 <2.0.0")
            assert not satisfies("2.1.0", ">=1.0.0 <2.0.0")


        def test_max_satisfying_basic():
            assert max_satisfying(["1.0.0", "1.2.0", "2.0.0"], "^1.0.0") == "1.2.0"
            assert max_satisfying(["3.0.0"], "^1.0.0") is None
    '''),
}

SEMVER_BUGS = [
    {
        "id": "semver-max_satisfying_string_compare",
        "mutations": [
            (
                "src/semver_tools/ranges.py",
                "    candidates = [Version.parse(x) for x in versions if satisfies(x, spec)]\n    return str(max(candidates)) if candidates else None",
                "    candidates = [x for x in versions if satisfies(x, spec)]\n    return max(candidates) if candidates else None",
            )
        ],
        "issue": "依赖解析选错版本：max_satisfying(['1.9.0', '1.10.0'], '^1.0.0') 返回了 1.9.0，应该返回更新的 1.10.0。",
        "hidden_tests": _d('''
            from semver_tools.ranges import max_satisfying


            def test_numeric_not_lexicographic():
                assert max_satisfying(["1.9.0", "1.10.0", "1.2.0"], "^1.0.0") == "1.10.0"


            def test_returns_normalized_string():
                assert max_satisfying(["1.0.0+build", "1.0.1"], "~1.0.0") == "1.0.1"
        '''),
    },
    {
        "id": "semver-release_vs_prerelease",
        "mutations": [
            (
                "src/semver_tools/version.py",
                "    if not a:\n        return False\n    if not b:\n        return True",
                "    if not a:\n        return True\n    if not b:\n        return False",
            )
        ],
        "issue": "正式版 1.0.0 发布后，升级工具仍然认为 1.0.0-rc.1 更新、继续选 rc 版本。按 SemVer 规范，正式版应高于同号的预发布版本。",
        "hidden_tests": _d('''
            from semver_tools.version import Version


            def test_release_greater_than_prerelease():
                assert Version.parse("1.0.0-rc.1") < Version.parse("1.0.0")
                assert not (Version.parse("1.0.0") < Version.parse("1.0.0-alpha"))
                assert max([Version.parse("1.0.0-rc.1"), Version.parse("1.0.0")]) == Version.parse("1.0.0")
        '''),
    },
    {
        "id": "semver-caret_zero_major",
        "mutations": [
            (
                "src/semver_tools/ranges.py",
                "    if v.major > 0:\n        return Version(v.major + 1, 0, 0)\n    if v.minor > 0:\n        return Version(0, v.minor + 1, 0)\n    return Version(0, 0, v.patch + 1)",
                "    return Version(v.major + 1, 0, 0)",
            )
        ],
        "issue": "^0.2.3 竟然匹配到了 0.3.0，导致装上了有破坏性变更的版本。0.x 阶段次版本号变化也应视为不兼容。",
        "hidden_tests": _d('''
            from semver_tools.ranges import satisfies


            def test_caret_zero_major():
                assert satisfies("0.2.9", "^0.2.3")
                assert not satisfies("0.3.0", "^0.2.3")


            def test_caret_zero_minor():
                assert not satisfies("0.0.4", "^0.0.3")
        '''),
    },
]

# ---------------------------------------------------------------- 4. date_utils
DATE_UTILS = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# date_utils\n\n月份加减、工作日计算、时间区间工具。\n",
    "src/date_utils/__init__.py": "",
    "src/date_utils/months.py": _d('''
        import calendar
        from datetime import date


        def days_in_month(year: int, month: int) -> int:
            return calendar.monthrange(year, month)[1]


        def add_months(d: date, n: int) -> date:
            """加减月份；目标月份没有该日时取当月最后一天（1 月 31 日 + 1 个月 = 2 月 28/29 日）。"""
            total = d.year * 12 + (d.month - 1) + n
            y, m = divmod(total, 12)
            m += 1
            day = min(d.day, days_in_month(y, m))
            return date(y, m, day)


        def quarter_of(d: date) -> int:
            return (d.month - 1) // 3 + 1
    '''),
    "src/date_utils/business.py": _d('''
        from datetime import date, timedelta


        def is_business_day(d: date, holidays: frozenset = frozenset()) -> bool:
            return d.weekday() < 5 and d not in holidays


        def business_days_between(start: date, end: date, holidays: frozenset = frozenset()) -> int:
            """[start, end) 区间内的工作日数量。"""
            if end < start:
                raise ValueError("end before start")
            count = 0
            cur = start
            while cur < end:
                if is_business_day(cur, holidays):
                    count += 1
                cur += timedelta(days=1)
            return count


        def add_business_days(d: date, n: int, holidays: frozenset = frozenset()) -> date:
            cur = d
            step = 1 if n >= 0 else -1
            remaining = abs(n)
            while remaining > 0:
                cur += timedelta(days=step)
                if is_business_day(cur, holidays):
                    remaining -= 1
            return cur
    '''),
    "src/date_utils/intervals.py": _d('''
        def overlaps(a: tuple, b: tuple) -> bool:
            """区间按左闭右开 [start, end) 处理，首尾相接不算重叠。"""
            return a[0] < b[1] and b[0] < a[1]


        def merge_intervals(intervals: list[tuple]) -> list[tuple]:
            out: list[tuple] = []
            for s, e in sorted(intervals):
                if out and s <= out[-1][1]:
                    out[-1] = (out[-1][0], max(out[-1][1], e))
                else:
                    out.append((s, e))
            return out
    '''),
    "tests/test_months.py": _d('''
        from datetime import date

        from date_utils.months import add_months, days_in_month, quarter_of


        def test_add_months_simple():
            assert add_months(date(2026, 3, 15), 2) == date(2026, 5, 15)
            assert add_months(date(2026, 11, 10), 3) == date(2027, 2, 10)


        def test_subtract_months():
            assert add_months(date(2026, 3, 15), -4) == date(2025, 11, 15)


        def test_days_in_month_leap():
            assert days_in_month(2028, 2) == 29


        def test_quarter():
            assert quarter_of(date(2026, 8, 1)) == 3
    '''),
    "tests/test_business.py": _d('''
        from datetime import date

        from date_utils.business import add_business_days, business_days_between


        def test_week_has_five_business_days():
            assert business_days_between(date(2026, 12, 7), date(2026, 12, 14)) == 5


        def test_holiday_excluded_in_count():
            assert business_days_between(date(2026, 12, 7), date(2026, 12, 14), frozenset({date(2026, 12, 9)})) == 4


        def test_add_business_days_skips_weekend():
            assert add_business_days(date(2026, 12, 11), 1) == date(2026, 12, 14)
    '''),
    "tests/test_intervals.py": _d('''
        from date_utils.intervals import merge_intervals, overlaps


        def test_overlap_true():
            assert overlaps((9, 11), (10, 12))


        def test_disjoint():
            assert not overlaps((9, 10), (11, 12))


        def test_merge():
            assert merge_intervals([(5, 7), (1, 3), (2, 4)]) == [(1, 4), (5, 7)]
    '''),
    "tests/test_legacy_fiscal.py": _d('''
        """历史遗留：财年季度（4 月起算）需求 ISS-120 尚未开发，与当前任务无关。"""

        from datetime import date

        from date_utils.months import quarter_of


        def test_fiscal_quarter_starts_in_april():
            assert quarter_of(date(2026, 4, 1)) == 1
    '''),
}

DATE_UTILS_BUGS = [
    {
        "id": "date_utils-month_end_clamp",
        "mutations": [("src/date_utils/months.py", "    day = min(d.day, days_in_month(y, m))\n", "    day = d.day\n")],
        "issue": "订阅续费报错：账单日是 1 月 31 日的用户，计算下个月续费日期时抛出 ValueError: day is out of range for month。",
        "hidden_tests": _d('''
            from datetime import date

            from date_utils.months import add_months


            def test_clamp_to_month_end():
                assert add_months(date(2026, 1, 31), 1) == date(2026, 2, 28)
                assert add_months(date(2028, 1, 31), 1) == date(2028, 2, 29)
                assert add_months(date(2026, 5, 31), -1) == date(2026, 4, 30)
        '''),
    },
    {
        "id": "date_utils-add_business_days_holidays",
        "mutations": [
            ("src/date_utils/business.py", "        if is_business_day(cur, holidays):\n            remaining -= 1", "        if is_business_day(cur):\n            remaining -= 1")
        ],
        "issue": "交付日期算早了：add_business_days 能跳过周末，但传进去的法定节假日没有被跳过。",
        "hidden_tests": _d('''
            from datetime import date

            from date_utils.business import add_business_days


            def test_skips_holidays():
                hol = frozenset({date(2026, 12, 14)})
                assert add_business_days(date(2026, 12, 11), 1, hol) == date(2026, 12, 15)
        '''),
    },
    {
        "id": "date_utils-touching_intervals",
        "mutations": [("src/date_utils/intervals.py", "return a[0] < b[1] and b[0] < a[1]", "return a[0] <= b[1] and b[0] <= a[1]")],
        "issue": "会议室预订冲突误报：9:00-10:00 和 10:00-11:00 两个预订被判定为冲突。时间区间应该按左闭右开处理。",
        "hidden_tests": _d('''
            from date_utils.intervals import overlaps


            def test_touching_intervals_do_not_overlap():
                assert not overlaps((9, 10), (10, 11))
                assert not overlaps((10, 11), (9, 10))
                assert overlaps((9, 10.5), (10, 11))
        '''),
    },
]

# ---------------------------------------------------------------- 5. lru_ttl_cache
LRU_CACHE = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# lru_ttl_cache\n\n带过期时间的 LRU 缓存与 memoize 装饰器。\n",
    "src/lru_ttl_cache/__init__.py": "",
    "src/lru_ttl_cache/cache.py": _d('''
        from collections import OrderedDict
        import time


        class LRUCache:
            """容量满时淘汰最久未使用（读或写都算使用）的条目；ttl_seconds 到期的条目视为不存在。"""

            def __init__(self, capacity: int, ttl_seconds: float | None = None, clock=time.monotonic) -> None:
                if capacity <= 0:
                    raise ValueError("capacity must be positive")
                self.capacity = capacity
                self.ttl = ttl_seconds
                self.clock = clock
                self._data: OrderedDict = OrderedDict()
                self.hits = 0
                self.misses = 0

            def _expired(self, expires_at: float | None) -> bool:
                return expires_at is not None and self.clock() >= expires_at

            def get(self, key, default=None):
                item = self._data.get(key)
                if item is None:
                    self.misses += 1
                    return default
                value, expires_at = item
                if self._expired(expires_at):
                    del self._data[key]
                    self.misses += 1
                    return default
                self._data.move_to_end(key)
                self.hits += 1
                return value

            def put(self, key, value) -> None:
                expires_at = self.clock() + self.ttl if self.ttl is not None else None
                if key in self._data:
                    self._data.move_to_end(key)
                self._data[key] = (value, expires_at)
                while len(self._data) > self.capacity:
                    self._data.popitem(last=False)

            def _purge_expired(self) -> None:
                for k in [k for k, (_v, e) in self._data.items() if self._expired(e)]:
                    del self._data[k]

            def __len__(self) -> int:
                self._purge_expired()
                return len(self._data)

            def hit_rate(self) -> float:
                total = self.hits + self.misses
                return self.hits / total if total else 0.0
    '''),
    "src/lru_ttl_cache/memoize.py": _d('''
        import functools

        _MISSING = object()


        def memoize(cache):
            """用给定缓存记住函数结果；任何返回值（包括 None、0）都会被缓存。"""

            def deco(fn):
                @functools.wraps(fn)
                def wrapper(*args, **kwargs):
                    key = (fn.__qualname__, args, tuple(sorted(kwargs.items())))
                    value = cache.get(key, _MISSING)
                    if value is _MISSING:
                        value = fn(*args, **kwargs)
                        cache.put(key, value)
                    return value

                return wrapper

            return deco
    '''),
    "tests/test_cache.py": _d('''
        import pytest

        from lru_ttl_cache.cache import LRUCache


        class Clock:
            def __init__(self):
                self.t = 0.0

            def __call__(self):
                return self.t


        def test_put_get():
            c = LRUCache(2)
            c.put("a", 1)
            assert c.get("a") == 1
            assert c.get("zz", "d") == "d"


        def test_evicts_oldest_insert():
            c = LRUCache(2)
            c.put("a", 1)
            c.put("b", 2)
            c.put("c", 3)
            assert c.get("a") is None and c.get("c") == 3


        def test_ttl_expiry_on_get():
            clk = Clock()
            c = LRUCache(2, ttl_seconds=10, clock=clk)
            c.put("a", 1)
            clk.t = 10
            assert c.get("a") is None


        def test_hit_rate():
            c = LRUCache(2)
            c.put("a", 1)
            c.get("a")
            c.get("b")
            assert c.hit_rate() == 0.5


        def test_invalid_capacity():
            with pytest.raises(ValueError):
                LRUCache(0)
    '''),
    "tests/test_memoize.py": _d('''
        from lru_ttl_cache.cache import LRUCache
        from lru_ttl_cache.memoize import memoize


        def test_memoize_caches_value():
            calls = []

            @memoize(LRUCache(8))
            def square(x):
                calls.append(x)
                return x * x

            assert square(3) == 9 and square(3) == 9
            assert calls == [3]
    '''),
}

LRU_CACHE_BUGS = [
    {
        "id": "lru_cache-get_not_refreshing",
        "mutations": [
            ("src/lru_ttl_cache/cache.py", "        self._data.move_to_end(key)\n        self.hits += 1", "        self.hits += 1")
        ],
        "issue": "缓存命中率异常低：一个热点 key 刚刚被读取过，插入新 key 时被淘汰的却正是它。淘汰的应该是最久未使用的条目。",
        "hidden_tests": _d('''
            from lru_ttl_cache.cache import LRUCache


            def test_get_refreshes_recency():
                c = LRUCache(2)
                c.put("hot", 1)
                c.put("cold", 2)
                assert c.get("hot") == 1
                c.put("new", 3)
                assert c.get("hot") == 1
                assert c.get("cold") is None
        '''),
    },
    {
        "id": "lru_cache-memoize_falsy",
        "mutations": [
            (
                "src/lru_ttl_cache/memoize.py",
                "            value = cache.get(key, _MISSING)\n            if value is _MISSING:",
                "            value = cache.get(key)\n            if not value:",
            )
        ],
        "issue": "被 @memoize 装饰的函数在返回 0、空列表或 None 时每次都会重新计算（调用次数一直增加），缓存对这些结果没有生效。",
        "hidden_tests": _d('''
            from lru_ttl_cache.cache import LRUCache
            from lru_ttl_cache.memoize import memoize


            def test_falsy_results_cached():
                calls = []

                @memoize(LRUCache(8))
                def zero(x):
                    calls.append(x)
                    return 0

                @memoize(LRUCache(8))
                def nothing(x):
                    calls.append(x)
                    return None

                zero(1)
                zero(1)
                nothing(2)
                nothing(2)
                assert calls == [1, 2]
        '''),
    },
    {
        "id": "lru_cache-len_counts_expired",
        "mutations": [
            ("src/lru_ttl_cache/cache.py", "    def __len__(self) -> int:\n        self._purge_expired()\n        return len(self._data)", "    def __len__(self) -> int:\n        return len(self._data)")
        ],
        "issue": "监控面板显示缓存一直是满的：已经过期的条目仍然算在 len(cache) 里。",
        "hidden_tests": _d('''
            from lru_ttl_cache.cache import LRUCache


            def test_len_excludes_expired():
                t = [0.0]
                c = LRUCache(4, ttl_seconds=5, clock=lambda: t[0])
                c.put("a", 1)
                c.put("b", 2)
                t[0] = 6
                c.put("c", 3)
                assert len(c) == 1
        '''),
    },
]

PROJECTS_A = {
    "shop_cart": (SHOP_CART, SHOP_CART_BUGS),
    "rate_limit": (RATE_LIMIT, RATE_LIMIT_BUGS),
    "semver_tools": (SEMVER, SEMVER_BUGS),
    "date_utils": (DATE_UTILS, DATE_UTILS_BUGS),
    "lru_ttl_cache": (LRU_CACHE, LRU_CACHE_BUGS),
}
