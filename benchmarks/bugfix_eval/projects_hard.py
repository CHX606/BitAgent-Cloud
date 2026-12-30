"""困难题集：3 个多模块项目、15 个任务，比经典 30 题更接近真实工作。

和经典题集的区别：
- 问题描述只说用户看到的现象，不点名文件和函数；
- 有的任务要同时改两个文件（两处缺陷共同造成一个现象）；
- 有“按需求开发新功能”的任务（隐藏测试按需求里写明的接口验收）；
- 有安全类缺陷（权限判断写反）；
- 记账项目带一条与任务无关、修复前就失败的历史用例。

格式与经典题集相同：{项目名: (正确代码文件, [缺陷])}，缺陷 = 对正确代码的精确替换 + 隐藏测试 + 问题描述。
"""

from __future__ import annotations

from textwrap import dedent


def _d(s: str) -> str:
    return dedent(s).lstrip("\n")


PYPROJECT = "[tool.pytest.ini_options]\npythonpath = ['src']\n"

# ============================================================ H1. inventory 库存
INVENTORY = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# inventory\n\n仓库库存：进货（加权平均成本）、订单整单预留、发货、低库存报表。\n",
    "src/inventory/__init__.py": "",
    "src/inventory/errors.py": _d('''
        class InventoryError(Exception):
            pass


        class InsufficientStock(InventoryError):
            pass
    '''),
    "src/inventory/units.py": _d('''
        """计量单位：每箱件数（箱规）。"""

        BOX_SIZE = {"PEN": 12, "NOTE": 20}


        def to_pieces(sku: str, qty: int, unit: str = "pcs") -> int:
            if unit == "pcs":
                return qty
            if unit == "box":
                if sku not in BOX_SIZE:
                    raise ValueError(f"{sku} 没有配置箱规")
                return qty * BOX_SIZE[sku]
            raise ValueError(f"不支持的单位：{unit}")
    '''),
    "src/inventory/costing.py": _d('''
        from decimal import ROUND_HALF_UP, Decimal


        def q4(x: Decimal) -> Decimal:
            return x.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)


        def weighted_average(old_qty: int, old_cost: Decimal, add_qty: int, add_cost: Decimal) -> Decimal:
            """移动加权平均单价。"""
            total = old_qty + add_qty
            if total == 0:
                return Decimal("0")
            return q4((old_cost * old_qty + add_cost * add_qty) / total)
    '''),
    "src/inventory/stock.py": _d('''
        from dataclasses import dataclass
        from decimal import ROUND_HALF_UP, Decimal

        from .costing import weighted_average
        from .errors import InsufficientStock, InventoryError
        from .units import to_pieces


        @dataclass
        class StockItem:
            sku: str
            on_hand: int = 0
            reserved: int = 0
            avg_cost: Decimal = Decimal("0")
            reorder_point: int = 0

            @property
            def available(self) -> int:
                return self.on_hand - self.reserved


        class StockLedger:
            def __init__(self) -> None:
                self.items: dict[str, StockItem] = {}
                self.reservations: dict[str, list[tuple[str, int]]] = {}

            def item(self, sku: str) -> StockItem:
                return self.items.setdefault(sku, StockItem(sku))

            def set_reorder_point(self, sku: str, point: int) -> None:
                self.item(sku).reorder_point = point

            def receive(self, sku: str, qty: int, unit_cost, unit: str = "pcs") -> None:
                pieces = to_pieces(sku, qty, unit)
                if pieces <= 0:
                    raise ValueError("进货数量必须大于 0")
                per_piece = Decimal(str(unit_cost)) * qty / pieces
                it = self.item(sku)
                it.avg_cost = weighted_average(it.on_hand, it.avg_cost, pieces, per_piece)
                it.on_hand += pieces

            def reserve(self, order_id: str, sku: str, qty: int) -> None:
                if qty <= 0:
                    raise ValueError("预留数量必须大于 0")
                it = self.item(sku)
                if it.available < qty:
                    raise InsufficientStock(f"{sku} 可用 {it.available}，需要 {qty}")
                it.reserved += qty
                self.reservations.setdefault(order_id, []).append((sku, qty))

            def release(self, order_id: str) -> None:
                for sku, qty in self.reservations.pop(order_id, []):
                    self.items[sku].reserved -= qty

            def ship(self, order_id: str) -> None:
                lines = self.reservations.pop(order_id, None)
                if lines is None:
                    raise InventoryError(f"订单 {order_id} 没有预留")
                for sku, qty in lines:
                    it = self.items[sku]
                    it.reserved -= qty
                    it.on_hand -= qty

            def inventory_value(self) -> Decimal:
                total = sum((it.avg_cost * it.on_hand for it in self.items.values()), Decimal("0"))
                return total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    '''),
    "src/inventory/orders.py": _d('''
        from .errors import InsufficientStock
        from .stock import StockLedger


        def allocate(ledger: StockLedger, order_id: str, lines: dict[str, int]) -> None:
            """整单预留：任何一行库存不足，整单都不预留。"""
            try:
                for sku, qty in lines.items():
                    ledger.reserve(order_id, sku, qty)
            except InsufficientStock:
                ledger.release(order_id)
                raise
    '''),
    "src/inventory/reports.py": _d('''
        from .stock import StockLedger


        def low_stock(ledger: StockLedger) -> list[tuple[str, int, int]]:
            """可用数量不高于补货点的商品 (sku, 可用, 缺口)，按缺口从大到小、缺口相同按 SKU 排序。
            补货点为 0 表示不跟踪。"""
            rows = []
            for it in ledger.items.values():
                if it.reorder_point and it.available <= it.reorder_point:
                    rows.append((it.sku, it.available, it.reorder_point - it.available))
            rows.sort(key=lambda r: (-r[2], r[0]))
            return rows
    '''),
    "tests/test_stock.py": _d('''
        from decimal import Decimal

        import pytest

        from inventory.errors import InsufficientStock, InventoryError
        from inventory.orders import allocate
        from inventory.stock import StockLedger


        def test_first_receipt_sets_cost_and_value():
            led = StockLedger()
            led.receive("PEN", 10, "1.50")
            assert led.items["PEN"].on_hand == 10
            assert led.items["PEN"].avg_cost == Decimal("1.5000")
            assert led.inventory_value() == Decimal("15.00")


        def test_reserve_more_than_available():
            led = StockLedger()
            led.receive("PEN", 3, "1")
            with pytest.raises(InsufficientStock):
                led.reserve("o1", "PEN", 4)


        def test_allocate_whole_order():
            led = StockLedger()
            led.receive("PEN", 10, "1")
            led.receive("NOTE", 5, "2")
            allocate(led, "o1", {"PEN": 4, "NOTE": 5})
            assert led.items["PEN"].available == 6
            assert led.items["NOTE"].available == 0


        def test_ship_reduces_on_hand():
            led = StockLedger()
            led.receive("PEN", 10, "1")
            led.reserve("o1", "PEN", 4)
            led.ship("o1")
            assert led.items["PEN"].on_hand == 6


        def test_ship_unknown_order():
            with pytest.raises(InventoryError):
                StockLedger().ship("nope")


        def test_release_unknown_order_is_noop():
            led = StockLedger()
            led.release("nope")
    '''),
    "tests/test_reports.py": _d('''
        from inventory.reports import low_stock
        from inventory.stock import StockLedger


        def test_low_stock_sorted_by_shortfall():
            led = StockLedger()
            for sku, qty, point in [("A", 1, 10), ("B", 2, 5), ("C", 50, 10), ("D", 0, 9)]:
                if qty:
                    led.receive(sku, qty, "1")
                led.set_reorder_point(sku, point)
            assert low_stock(led) == [("A", 1, 9), ("D", 0, 9), ("B", 2, 3)]


        def test_untracked_items_are_ignored():
            led = StockLedger()
            led.item("X")
            assert low_stock(led) == []
    '''),
}

INVENTORY_BUGS = [
    {
        "id": "inventory-allocate_leaks_reservation",
        "issue": (
            "最近经常出现：一个订单因为某个商品缺货下单失败以后，其他商品的可用库存也莫名其妙变少了，"
            "别的订单跟着下不了单。重启服务后又恢复正常。"
        ),
        "mutations": [
            ("src/inventory/orders.py", "        ledger.release(order_id)\n        raise", "        raise"),
        ],
        "hidden_tests": _d('''
            import pytest

            from inventory.errors import InsufficientStock
            from inventory.orders import allocate
            from inventory.stock import StockLedger


            def test_failed_order_keeps_nothing_reserved():
                led = StockLedger()
                led.receive("PEN", 10, "1")
                led.receive("NOTE", 1, "1")
                with pytest.raises(InsufficientStock):
                    allocate(led, "o1", {"PEN": 6, "NOTE": 2})
                assert led.items["PEN"].available == 10
                assert "o1" not in led.reservations
                allocate(led, "o2", {"PEN": 10})
                assert led.items["PEN"].available == 0
        '''),
    },
    {
        "id": "inventory-average_cost_wrong",
        "issue": (
            "财务反馈库存估值和账面对不上，偏差还不小。只进过一批货的商品没问题，"
            "同一商品分几批、而且每批数量差别很大的时候偏差最明显。"
        ),
        "mutations": [
            (
                "src/inventory/costing.py",
                "    return q4((old_cost * old_qty + add_cost * add_qty) / total)",
                "    if old_qty == 0:\n        return q4(add_cost)\n    return q4((old_cost + add_cost) / 2)",
            ),
        ],
        "hidden_tests": _d('''
            from decimal import Decimal

            from inventory.stock import StockLedger


            def test_weighted_average_over_batches():
                led = StockLedger()
                led.receive("PEN", 10, "10")
                led.receive("PEN", 30, "20")
                assert led.items["PEN"].avg_cost == Decimal("17.5000")
                assert led.inventory_value() == Decimal("700.00")
                led.receive("PEN", 60, "5")
                assert led.inventory_value() == Decimal("1000.00")
        '''),
    },
    {
        "id": "inventory-reservations_ignored",
        "issue": (
            "两个问题，仓库怀疑是相关的：一是低库存报表不准，有些商品被订单大量预留、实际已经没多少可卖了，"
            "报表里却没有；二是订单发货以后，商品的可用数量比实际少了一截。"
        ),
        "mutations": [
            ("src/inventory/reports.py", "it.available <= it.reorder_point:", "it.on_hand <= it.reorder_point:"),
            ("src/inventory/stock.py", "            it.reserved -= qty\n            it.on_hand -= qty", "            it.on_hand -= qty"),
        ],
        "hidden_tests": _d('''
            from inventory.reports import low_stock
            from inventory.stock import StockLedger


            def test_report_uses_available_quantity():
                led = StockLedger()
                led.receive("PEN", 10, "1")
                led.set_reorder_point("PEN", 5)
                led.reserve("o1", "PEN", 8)
                assert low_stock(led) == [("PEN", 2, 3)]


            def test_ship_frees_the_reservation():
                led = StockLedger()
                led.receive("PEN", 10, "1")
                led.reserve("o1", "PEN", 4)
                led.ship("o1")
                it = led.items["PEN"]
                assert (it.on_hand, it.reserved, it.available) == (6, 0, 6)
        '''),
    },
    {
        "id": "inventory-feature_receive_by_box",
        "issue": (
            "新需求：现在只能按件进货，但采购经常整箱到货。希望 StockLedger.receive 增加可选参数 unit："
            "'pcs'（默认，按件）或 'box'（按箱，按 inventory.units.BOX_SIZE 里配置的每箱件数换算成件）。"
            "按箱进货时 unit_cost 是每箱的价格，平均成本仍然按每件计算。"
            "没有配置箱规的商品按箱进货，或者传了不认识的单位，都要抛 ValueError。"
        ),
        "mutations": [
            ("src/inventory/stock.py", "from .units import to_pieces\n", ""),
            (
                "src/inventory/stock.py",
                "    def receive(self, sku: str, qty: int, unit_cost, unit: str = \"pcs\") -> None:",
                "    def receive(self, sku: str, qty: int, unit_cost) -> None:",
            ),
            ("src/inventory/stock.py", "        pieces = to_pieces(sku, qty, unit)\n", "        pieces = qty\n"),
            (
                "src/inventory/units.py",
                _d('''
                    def to_pieces(sku: str, qty: int, unit: str = "pcs") -> int:
                        if unit == "pcs":
                            return qty
                        if unit == "box":
                            if sku not in BOX_SIZE:
                                raise ValueError(f"{sku} 没有配置箱规")
                            return qty * BOX_SIZE[sku]
                        raise ValueError(f"不支持的单位：{unit}")
                '''),
                "",
            ),
        ],
        "hidden_tests": _d('''
            from decimal import Decimal

            import pytest

            from inventory.stock import StockLedger


            def test_receive_boxes():
                led = StockLedger()
                led.receive("PEN", 2, "24", unit="box")
                assert led.items["PEN"].on_hand == 24
                assert led.items["PEN"].avg_cost == Decimal("2.0000")
                led.receive("PEN", 6, "3")
                assert led.items["PEN"].on_hand == 30
                assert led.inventory_value() == Decimal("66.00")


            def test_box_without_size_or_bad_unit():
                led = StockLedger()
                with pytest.raises(ValueError):
                    led.receive("GLUE", 1, "5", unit="box")
                with pytest.raises(ValueError):
                    led.receive("PEN", 1, "5", unit="crate")
        '''),
    },
    {
        "id": "inventory-reorder_boundary",
        "issue": "补货提醒漏了一些商品：仓库说有些商品的可用数量已经降到补货点了，低库存报表里却没有它们。",
        "mutations": [
            ("src/inventory/reports.py", "it.available <= it.reorder_point:", "it.available < it.reorder_point:"),
        ],
        "hidden_tests": _d('''
            from inventory.reports import low_stock
            from inventory.stock import StockLedger


            def test_exactly_at_reorder_point_is_reported():
                led = StockLedger()
                led.receive("PEN", 5, "1")
                led.set_reorder_point("PEN", 5)
                led.receive("NOTE", 2, "1")
                led.set_reorder_point("NOTE", 4)
                assert low_stock(led) == [("NOTE", 2, 2), ("PEN", 5, 0)]
        '''),
    },
]

# ============================================================ H2. booking 会议室预订
BOOKING = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# booking\n\n会议室预订：营业时间、时长上限、容量、冲突检测、每周例会、空闲会议室搜索、取消权限。\n",
    "src/booking/__init__.py": "",
    "src/booking/errors.py": _d('''
        class BookingError(Exception):
            pass


        class PermissionDenied(BookingError):
            pass
    '''),
    "src/booking/timeutil.py": _d('''
        import re

        _HM = re.compile(r"^([01]\\d|2[0-3]):([0-5]\\d)$")


        def parse_hm(text: str) -> int:
            """'HH:MM' -> 当天的分钟数。"""
            m = _HM.match(text)
            if not m:
                raise ValueError(f"时间格式应为 HH:MM：{text!r}")
            return int(m.group(1)) * 60 + int(m.group(2))


        def overlaps(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
            """半开区间 [start, end) 是否重叠。"""
            return a_start < b_end and b_start < a_end
    '''),
    "src/booking/rooms.py": _d('''
        from dataclasses import dataclass, field


        @dataclass(frozen=True)
        class Room:
            name: str
            capacity: int
            features: frozenset = field(default_factory=frozenset)
    '''),
    "src/booking/service.py": _d('''
        from dataclasses import dataclass

        from .errors import BookingError, PermissionDenied
        from .rooms import Room
        from .timeutil import overlaps, parse_hm

        OPEN_MIN, CLOSE_MIN = 8 * 60, 20 * 60
        MAX_DURATION_MIN = 4 * 60
        DAILY_LIMIT_MIN = 6 * 60


        @dataclass
        class Booking:
            id: str
            room: str
            owner: str
            day: object
            start: int
            end: int
            attendees: int
            cancelled: bool = False


        class BookingService:
            def __init__(self, rooms: list[Room], admins: set[str] | None = None) -> None:
                self.rooms = {r.name: r for r in rooms}
                self.admins = set(admins or ())
                self.bookings: dict[str, Booking] = {}
                self._seq = 0

            def active(self, room: str, day) -> list[Booking]:
                return [b for b in self.bookings.values() if b.room == room and b.day == day and not b.cancelled]

            def check_slot(self, room: str, day, start: str, end: str, attendees: int = 1) -> tuple[int, int]:
                s, e = parse_hm(start), parse_hm(end)
                if room not in self.rooms:
                    raise BookingError(f"会议室不存在：{room}")
                if not (OPEN_MIN <= s < e <= CLOSE_MIN):
                    raise BookingError("只能预订 08:00-20:00 之间的时段")
                if e - s > MAX_DURATION_MIN:
                    raise BookingError("单次最长 4 小时")
                if attendees > self.rooms[room].capacity:
                    raise BookingError("参会人数超过会议室容量")
                for b in self.active(room, day):
                    if overlaps(s, e, b.start, b.end):
                        raise BookingError(f"与 {b.id} 冲突")
                return s, e

            def book(self, room: str, owner: str, day, start: str, end: str, attendees: int = 1) -> Booking:
                s, e = self.check_slot(room, day, start, end, attendees)
                used = sum(b.end - b.start for b in self.bookings.values() if b.owner == owner and b.day == day and not b.cancelled)
                if used + (e - s) > DAILY_LIMIT_MIN:
                    raise BookingError("每人每天最多预订 6 小时")
                self._seq += 1
                b = Booking(f"B{self._seq}", room, owner, day, s, e, attendees)
                self.bookings[b.id] = b
                return b

            def cancel(self, booking_id: str, user: str) -> None:
                b = self.bookings.get(booking_id)
                if b is None:
                    raise BookingError(f"预订不存在：{booking_id}")
                if b.cancelled:
                    raise BookingError("这个预订已经取消过了")
                if user != b.owner and user not in self.admins:
                    raise PermissionDenied("只有预订人或管理员可以取消")
                b.cancelled = True
    '''),
    "src/booking/recurring.py": _d('''
        from datetime import date, timedelta

        from .service import Booking, BookingService


        def book_weekly(service: BookingService, room: str, owner: str, first_day: date, weeks: int,
                        start: str, end: str, attendees: int = 1, holidays: frozenset = frozenset()) -> list[Booking]:
            """每周同一时间的例会，节假日跳过。任何一周订不了，整组都不预订。"""
            days = [first_day + timedelta(weeks=i) for i in range(weeks)]
            days = [d for d in days if d not in holidays]
            for day in days:
                service.check_slot(room, day, start, end, attendees)
            return [service.book(room, owner, day, start, end, attendees) for day in days]
    '''),
    "src/booking/search.py": _d('''
        from .service import BookingService
        from .timeutil import parse_hm


        def free_rooms(service: BookingService, day, start: str, end: str, min_capacity: int = 1,
                       features: tuple = ()) -> list[str]:
            """该时段空闲、容量和设备满足要求的会议室，按容量从小到大（同容量按名字）。"""
            s, e = parse_hm(start), parse_hm(end)
            out = []
            for room in sorted(service.rooms.values(), key=lambda r: (r.capacity, r.name)):
                if room.capacity < min_capacity or not set(features) <= room.features:
                    continue
                busy = any(b.start < e and s < b.end for b in service.active(room.name, day))
                if not busy:
                    out.append(room.name)
            return out
    '''),
    "tests/conftest.py": _d('''
        import pytest

        from booking.rooms import Room
        from booking.service import BookingService


        @pytest.fixture
        def svc():
            rooms = [
                Room("A", 10, frozenset({"tv"})),
                Room("B", 4),
                Room("C", 20, frozenset({"tv", "vc"})),
            ]
            return BookingService(rooms, admins={"admin"})
    '''),
    "tests/test_service.py": _d('''
        from datetime import date

        import pytest

        from booking.errors import BookingError

        D = date(2026, 3, 2)


        def test_book_and_reject_overlap(svc):
            svc.book("A", "u1", D, "10:00", "11:00")
            with pytest.raises(BookingError):
                svc.book("A", "u2", D, "10:30", "11:30")
            svc.book("A", "u2", D, "11:30", "12:00")


        def test_business_hours_duration_capacity(svc):
            with pytest.raises(BookingError):
                svc.book("A", "u1", D, "07:30", "09:00")
            with pytest.raises(BookingError):
                svc.book("A", "u1", D, "09:00", "13:30")
            with pytest.raises(BookingError):
                svc.book("B", "u1", D, "09:00", "10:00", attendees=5)


        def test_owner_can_cancel(svc):
            b = svc.book("A", "u1", D, "10:00", "11:00")
            svc.cancel(b.id, "u1")
            with pytest.raises(BookingError):
                svc.cancel(b.id, "u1")
            svc.book("A", "u2", D, "10:00", "11:00")


        def test_bad_time_format(svc):
            with pytest.raises(ValueError):
                svc.book("A", "u1", D, "9:00", "10:00")
    '''),
    "tests/test_recurring_and_search.py": _d('''
        from datetime import date

        from booking.recurring import book_weekly
        from booking.search import free_rooms

        D = date(2026, 3, 2)


        def test_weekly_skips_holidays(svc):
            made = book_weekly(svc, "A", "u1", D, 4, "09:00", "10:00", holidays=frozenset({date(2026, 3, 16)}))
            assert [b.day for b in made] == [date(2026, 3, 2), date(2026, 3, 9), date(2026, 3, 23)]


        def test_free_rooms_sorted_and_filtered(svc):
            assert free_rooms(svc, D, "09:00", "10:00") == ["B", "A", "C"]
            assert free_rooms(svc, D, "09:00", "10:00", min_capacity=5, features=("tv",)) == ["A", "C"]


        def test_free_rooms_excludes_meeting_starting_inside(svc):
            svc.book("B", "u1", D, "09:30", "10:30")
            assert free_rooms(svc, D, "09:00", "10:00") == ["A", "C"]
    '''),
}

BOOKING_BUGS = [
    {
        "id": "booking-back_to_back_conflict",
        "issue": "大家反映连着开的会订不上：同一个会议室，上一个会 10:00 结束，下一个会从 10:00 开始，系统提示冲突。",
        "mutations": [
            ("src/booking/timeutil.py", "    return a_start < b_end and b_start < a_end", "    return a_start <= b_end and b_start <= a_end"),
        ],
        "hidden_tests": _d('''
            from datetime import date

            import pytest

            from booking.errors import BookingError
            from booking.search import free_rooms

            D = date(2026, 3, 2)


            def test_back_to_back_is_allowed(svc):
                svc.book("A", "u1", D, "10:00", "11:00")
                svc.book("A", "u2", D, "11:00", "12:00")
                svc.book("A", "u3", D, "09:00", "10:00")
                with pytest.raises(BookingError):
                    svc.book("A", "u4", D, "10:59", "11:01")
                assert "A" in free_rooms(svc, D, "12:00", "13:00")
        '''),
    },
    {
        "id": "booking-weekly_partial_booking",
        "issue": (
            "订每周例会时，如果其中某一周那个时段已经被别人占了，系统会报冲突，这没问题；"
            "但冲突之前那几周却已经被订上了，会议室被白白占着，还得一个个手动去取消。"
        ),
        "mutations": [
            ("src/booking/recurring.py", "    for day in days:\n        service.check_slot(room, day, start, end, attendees)\n", ""),
        ],
        "hidden_tests": _d('''
            from datetime import date

            import pytest

            from booking.errors import BookingError
            from booking.recurring import book_weekly


            def test_conflict_in_week_three_books_nothing(svc):
                svc.book("A", "other", date(2026, 3, 16), "09:30", "10:30")
                with pytest.raises(BookingError):
                    book_weekly(svc, "A", "u1", date(2026, 3, 2), 4, "09:00", "10:00")
                assert [b for b in svc.bookings.values() if b.owner == "u1" and not b.cancelled] == []
                made = book_weekly(svc, "A", "u1", date(2026, 3, 2), 2, "09:00", "10:00")
                assert len(made) == 2
        '''),
    },
    {
        "id": "booking-search_misses_long_meetings",
        "issue": (
            "空闲会议室搜索不靠谱：搜 14:00-15:00 的空房，结果里有 A 会议室，"
            "可 A 整个下午（13:00-18:00）都被订了，点进去预订又提示冲突。"
        ),
        "mutations": [
            ("src/booking/search.py", "busy = any(b.start < e and s < b.end for b in", "busy = any(s <= b.start < e for b in"),
        ],
        "hidden_tests": _d('''
            from datetime import date

            from booking.search import free_rooms

            D = date(2026, 3, 2)


            def test_meeting_covering_the_slot_makes_room_busy(svc):
                svc.book("A", "u1", D, "13:00", "17:00")
                svc.book("C", "u2", D, "13:30", "14:30")
                assert free_rooms(svc, D, "14:00", "15:00") == ["B"]
                assert free_rooms(svc, D, "17:00", "18:00") == ["B", "A", "C"]
        '''),
    },
    {
        "id": "booking-feature_daily_limit",
        "issue": (
            "公司新规定：每个人每天在所有会议室合计最多预订 6 小时（已取消的不算），"
            "超出时 BookingService.book 要拒绝并抛 BookingError。不同日期分别计算。"
        ),
        "mutations": [
            (
                "src/booking/service.py",
                "        used = sum(b.end - b.start for b in self.bookings.values() if b.owner == owner and b.day == day and not b.cancelled)\n"
                "        if used + (e - s) > DAILY_LIMIT_MIN:\n"
                "            raise BookingError(\"每人每天最多预订 6 小时\")\n",
                "",
            ),
            ("src/booking/service.py", "DAILY_LIMIT_MIN = 6 * 60\n", ""),
        ],
        "hidden_tests": _d('''
            from datetime import date

            import pytest

            from booking.errors import BookingError

            D = date(2026, 3, 2)


            def test_six_hours_per_person_per_day(svc):
                svc.book("A", "u1", D, "08:00", "12:00")
                b = svc.book("B", "u1", D, "13:00", "15:00")
                with pytest.raises(BookingError):
                    svc.book("C", "u1", D, "15:00", "15:30")
                svc.book("C", "u2", D, "15:00", "15:30")
                svc.book("C", "u1", date(2026, 3, 3), "08:00", "12:00")
                svc.cancel(b.id, "u1")
                svc.book("C", "u1", D, "16:00", "18:00")
        '''),
    },
    {
        "id": "booking-cancel_permission_inverted",
        "issue": "行政同事（管理员）没法取消别人订的会议室；反倒有同事说，他随手就把别人的会给取消了。",
        "mutations": [
            (
                "src/booking/service.py",
                "        if user != b.owner and user not in self.admins:",
                "        if user != b.owner and user in self.admins:",
            ),
        ],
        "hidden_tests": _d('''
            from datetime import date

            import pytest

            from booking.errors import PermissionDenied

            D = date(2026, 3, 2)


            def test_only_owner_or_admin_can_cancel(svc):
                b = svc.book("A", "u1", D, "10:00", "11:00")
                with pytest.raises(PermissionDenied):
                    svc.cancel(b.id, "stranger")
                assert not b.cancelled
                svc.cancel(b.id, "admin")
                assert b.cancelled
        '''),
    },
]

# ============================================================ H3. ledger 记账分摊
_SPLIT_WEIGHTS = _d('''
    def split_weights(total: int, weights: dict[str, int]) -> dict[str, int]:
        """按权重分摊（最大余数法）：先按比例向下取整，剩下的分按小数部分从大到小补，小数部分相同按名字顺序。"""
        if not weights or any(w <= 0 for w in weights.values()):
            raise ValueError("权重必须是正整数")
        wsum = sum(weights.values())
        shares = {p: total * w // wsum for p, w in weights.items()}
        left = total - sum(shares.values())
        order = sorted(weights, key=lambda p: (-(total * weights[p] % wsum), p))
        for p in order[:left]:
            shares[p] += 1
        return shares
''')

LEDGER = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# ledger\n\n多人记账：金额解析、平均/按比例分摊、余额、结算建议、CSV 导入、外币换算。金额一律用“分”的整数。\n",
    "src/ledger/__init__.py": "",
    "src/ledger/money.py": _d('''
        from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


        def parse_amount(text: str) -> int:
            """'1,234.5' -> 123450（分）。不接受负数。"""
            try:
                value = Decimal(text.strip().replace(",", ""))
            except InvalidOperation as exc:
                raise ValueError(f"金额格式不对：{text!r}") from exc
            if value < 0:
                raise ValueError("金额不能为负")
            return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


        def fmt(cents: int) -> str:
            sign = "-" if cents < 0 else ""
            cents = abs(cents)
            return f"{sign}{cents // 100}.{cents % 100:02d}"
    '''),
    "src/ledger/split.py": _d('''
        def split_equal(total: int, people: list[str]) -> dict[str, int]:
            """平均分摊；分不尽的分从排在前面的人开始每人多摊 1 分。"""
            if not people:
                raise ValueError("至少要有一个人分摊")
            base, rem = divmod(total, len(people))
            return {p: base + (1 if i < rem else 0) for i, p in enumerate(people)}
    ''') + "\n\n" + _SPLIT_WEIGHTS,
    "src/ledger/groups.py": _d('''
        from .money import parse_amount
        from .split import split_equal, split_weights


        class Group:
            def __init__(self, members: list[str]) -> None:
                self.members = list(members)
                self.balances = {m: 0 for m in members}

            def add_expense(self, payer: str, amount, participants: list[str] | None = None,
                            method: str = "equal", weights: dict[str, int] | None = None) -> None:
                cents = parse_amount(amount) if isinstance(amount, str) else int(amount)
                participants = list(participants or self.members)
                unknown = [p for p in [payer, *participants, *(weights or {})] if p not in self.balances]
                if unknown:
                    raise ValueError(f"不在群组里：{unknown}")
                if method == "equal":
                    shares = split_equal(cents, participants)
                elif method == "weights":
                    if not weights:
                        raise ValueError("按比例分摊需要 weights")
                    shares = split_weights(cents, weights)
                else:
                    raise ValueError(f"不支持的分摊方式：{method}")
                self.balances[payer] += cents
                for p, share in shares.items():
                    self.balances[p] -= share
    '''),
    "src/ledger/settle.py": _d('''
        def settle(balances: dict[str, int]) -> list[tuple[str, str, int]]:
            """结算建议 (付款人, 收款人, 分)：欠得最多的人先还给被欠得最多的人；金额相同按名字排序。
            余额为 0 的人不出现在建议里。"""
            if sum(balances.values()) != 0:
                raise ValueError("余额加总必须为 0")
            debtors = sorted(([-b, p] for p, b in balances.items() if b < 0), key=lambda x: (-x[0], x[1]))
            creditors = sorted(([b, p] for p, b in balances.items() if b > 0), key=lambda x: (-x[0], x[1]))
            out = []
            i = j = 0
            while i < len(debtors) and j < len(creditors):
                pay = min(debtors[i][0], creditors[j][0])
                out.append((debtors[i][1], creditors[j][1], pay))
                debtors[i][0] -= pay
                creditors[j][0] -= pay
                if debtors[i][0] == 0:
                    i += 1
                if creditors[j][0] == 0:
                    j += 1
            return out
    '''),
    "src/ledger/importer.py": _d('''
        """CSV 导入：表头 payer,amount,participants；participants 用分号分隔，留空表示全员。整批校验通过才入账。"""

        import csv
        import io

        from .groups import Group
        from .money import parse_amount


        def import_csv(text: str, group: Group) -> int:
            rows = list(csv.reader(io.StringIO(text)))
            if not rows or [c.strip() for c in rows[0]] != ["payer", "amount", "participants"]:
                raise ValueError("表头应为 payer,amount,participants")
            parsed = []
            for lineno, row in enumerate(rows[1:], start=2):
                if not any(c.strip() for c in row):
                    continue
                if len(row) != 3:
                    raise ValueError(f"第 {lineno} 行应有 3 列")
                payer, amount, who = (c.strip() for c in row)
                participants = [p for p in who.split(";") if p] or None
                parsed.append((payer, parse_amount(amount), participants))
            for payer, cents, participants in parsed:
                group.add_expense(payer, cents, participants)
            return len(parsed)
    '''),
    "src/ledger/fx.py": _d('''
        from decimal import ROUND_HALF_UP, Decimal

        RATES = {"CNY": Decimal("1"), "USD": Decimal("7.1234"), "JPY": Decimal("0.0482")}


        def to_cny_cents(amount: str, currency: str) -> int:
            """外币金额换算成人民币（分），四舍五入到分。"""
            if currency not in RATES:
                raise ValueError(f"不支持的币种：{currency}")
            cny = Decimal(amount.replace(",", "")) * RATES[currency]
            return int((cny * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    '''),
    "tests/test_money_split.py": _d('''
        import pytest

        from ledger.money import fmt, parse_amount
        from ledger.split import split_equal


        def test_parse_amount():
            assert parse_amount("12.3") == 1230
            assert parse_amount(" 1,234.50 ") == 123450
            with pytest.raises(ValueError):
                parse_amount("abc")
            with pytest.raises(ValueError):
                parse_amount("-1")


        def test_fmt():
            assert fmt(123450) == "1234.50"
            assert fmt(5) == "0.05"


        def test_split_equal_even():
            assert split_equal(100, ["a", "b", "c", "d"]) == {"a": 25, "b": 25, "c": 25, "d": 25}
    '''),
    "tests/test_group_settle.py": _d('''
        from ledger.groups import Group
        from ledger.settle import settle


        def test_equal_expense_balances():
            g = Group(["甲", "乙", "丙"])
            g.add_expense("甲", "90")
            assert g.balances == {"甲": 6000, "乙": -3000, "丙": -3000}


        def test_settle_simple():
            assert settle({"a": 50, "b": -50}) == [("b", "a", 50)]
            assert settle({"a": 70, "b": -50, "c": -20}) == [("b", "a", 50), ("c", "a", 20)]
    '''),
    "tests/test_import_fx.py": _d('''
        from ledger.fx import to_cny_cents
        from ledger.groups import Group
        from ledger.importer import import_csv


        def test_import_simple_rows():
            g = Group(["a", "b"])
            n = import_csv("payer,amount,participants\\na,10,\\nb,4,a;b\\n", g)
            assert n == 2
            assert g.balances == {"a": 300, "b": -300}


        def test_fx_basic():
            assert to_cny_cents("1000", "JPY") == 4820
            assert to_cny_cents("10", "USD") == 7123
    '''),
    "tests/test_legacy_report.py": _d('''
        """历史遗留：负数金额改用括号显示（ISS-12，尚未排期，与当前任务无关）。"""

        from ledger.money import fmt


        def test_negative_amount_uses_parentheses():
            assert fmt(-5) == "(0.05)"
    '''),
}

LEDGER_BUGS = [
    {
        "id": "ledger-split_loses_cents",
        "issue": "群组里所有人的余额加起来不等于 0，结算时总报错。看起来是有些账单分摊以后，总会差一两分钱。",
        "mutations": [
            ("src/ledger/split.py", "    return {p: base + (1 if i < rem else 0) for i, p in enumerate(people)}", "    return {p: base for p in people}"),
        ],
        "hidden_tests": _d('''
            from ledger.groups import Group
            from ledger.settle import settle
            from ledger.split import split_equal


            def test_remainder_cents_are_kept():
                assert split_equal(10000, ["a", "b", "c"]) == {"a": 3334, "b": 3333, "c": 3333}
                g = Group(["a", "b", "c"])
                g.add_expense("a", "100")
                g.add_expense("b", "0.05")
                assert sum(g.balances.values()) == 0
                assert settle(g.balances)
        '''),
    },
    {
        "id": "ledger-zero_transfers",
        "issue": (
            "结算建议里出现了 0 元转账，比如“小王 转给 小李 0.00 元”，用户很困惑，还以为系统出错了。"
            "另外财务反馈转账建议的顺序也不对：应该是欠得最多的人先还。"
        ),
        "mutations": [
            (
                "src/ledger/settle.py",
                "debtors = sorted(([-b, p] for p, b in balances.items() if b < 0), key=lambda x: (-x[0], x[1]))",
                "debtors = sorted(([-b, p] for p, b in balances.items() if b <= 0), key=lambda x: x[1])",
            ),
        ],
        "hidden_tests": _d('''
            from ledger.settle import settle


            def test_zero_balance_people_are_left_out():
                assert settle({"a": 30, "b": 0, "c": -30, "d": 0}) == [("c", "a", 30)]
                assert settle({"a": 0, "b": 0}) == []
                assert settle({"a": 100, "b": -10, "c": -90}) == [("c", "a", 90), ("b", "a", 10)]
        '''),
    },
    {
        "id": "ledger-import_quoted_amounts",
        "issue": (
            "从表格软件导出的账单导入失败：金额超过一千的那几行（表格导出时金额带了千分位逗号，并且自动加了引号），"
            "要么报错说列数不对，要么金额变得很离谱。"
        ),
        "mutations": [
            ("src/ledger/importer.py", "    rows = list(csv.reader(io.StringIO(text)))", "    rows = [line.split(\",\") for line in text.splitlines()]"),
        ],
        "hidden_tests": _d('''
            from ledger.groups import Group
            from ledger.importer import import_csv


            def test_quoted_thousands_separator():
                g = Group(["a", "b"])
                text = 'payer,amount,participants\\na,"1,234.50",a;b\\nb,"2,000",\\n'
                assert import_csv(text, g) == 2
                assert g.balances == {"a": 61725 - 100000, "b": -61725 + 100000}
        '''),
    },
    {
        "id": "ledger-feature_weighted_split",
        "issue": (
            "新需求：支持按比例分摊。Group.add_expense(payer, amount, method='weights', weights={'甲': 2, '乙': 1}) "
            "按权重分摊给 weights 里的人（weights 里的人都必须是群组成员）。"
            "按比例算出来不是整分时：每人先向下取整，剩下的分按小数部分从大到小每人补 1 分，小数部分相同的按名字排序。"
            "method='weights' 但没给 weights、或者权重不是正整数，都要抛 ValueError。"
            "分摊函数请放在 ledger.split.split_weights(total_cents, weights) -> dict。"
        ),
        "mutations": [
            ("src/ledger/groups.py", "from .split import split_equal, split_weights\n", "from .split import split_equal\n"),
            (
                "src/ledger/groups.py",
                "        elif method == \"weights\":\n"
                "            if not weights:\n"
                "                raise ValueError(\"按比例分摊需要 weights\")\n"
                "            shares = split_weights(cents, weights)\n",
                "",
            ),
            ("src/ledger/split.py", "\n\n" + _SPLIT_WEIGHTS, ""),
        ],
        "hidden_tests": _d('''
            import pytest

            from ledger.groups import Group


            def test_split_weights_largest_remainder():
                from ledger.split import split_weights

                assert split_weights(100, {"a": 1, "b": 1, "c": 1}) == {"a": 34, "b": 33, "c": 33}
                assert split_weights(1000, {"x": 2, "y": 1}) == {"x": 667, "y": 333}
                assert split_weights(10, {"p": 3, "q": 3, "r": 1}) == {"p": 4, "q": 4, "r": 2}


            def test_group_weighted_expense():
                g = Group(["甲", "乙", "丙"])
                g.add_expense("丙", "30", method="weights", weights={"甲": 2, "乙": 1})
                assert g.balances == {"甲": -2000, "乙": -1000, "丙": 3000}
                with pytest.raises(ValueError):
                    g.add_expense("甲", "10", method="weights")
                with pytest.raises(ValueError):
                    g.add_expense("甲", "10", method="weights", weights={"乙": 0})
        '''),
    },
    {
        "id": "ledger-fx_rounding",
        "issue": "外币账单换算成人民币以后，偶尔比手算少一分钱，用户截图投诉了好几次。",
        "mutations": [
            ("src/ledger/fx.py", "    return int((cny * 100).quantize(Decimal(\"1\"), rounding=ROUND_HALF_UP))", "    return int(cny * 100)"),
        ],
        "hidden_tests": _d('''
            from ledger.fx import to_cny_cents


            def test_rounds_half_up_to_cents():
                assert to_cny_cents("1234", "JPY") == 5948
                assert to_cny_cents("0.07", "USD") == 50
                assert to_cny_cents("1,000", "USD") == 712340
        '''),
    },
]

PROJECTS_HARD = {
    "inventory": (INVENTORY, INVENTORY_BUGS),
    "booking": (BOOKING, BOOKING_BUGS),
    "ledger": (LEDGER, LEDGER_BUGS),
}
