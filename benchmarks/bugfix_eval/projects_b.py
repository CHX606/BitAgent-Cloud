"""评测项目 6-10：文本 slug、库存分仓、账单报表、权限策略、重试策略。"""

from __future__ import annotations

from benchmarks.bugfix_eval.projects_a import PYPROJECT, _d

# ---------------------------------------------------------------- 6. text_slug
TEXT_SLUG = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# text_slug\n\n生成 URL slug、按词截断摘要、生成不重复 slug。\n",
    "src/text_slug/__init__.py": "",
    "src/text_slug/slugify.py": _d('''
        import re
        import unicodedata

        _NON_ALNUM = re.compile(r"[^a-z0-9]+")


        def slugify(text: str, max_length: int = 60) -> str:
            """转为小写 ASCII，去掉重音符号（é -> e），非字母数字合并为单个连字符。"""
            norm = unicodedata.normalize("NFKD", text)
            ascii_text = norm.encode("ascii", "ignore").decode("ascii").lower()
            slug = _NON_ALNUM.sub("-", ascii_text).strip("-")
            if len(slug) > max_length:
                slug = slug[:max_length].rstrip("-")
            return slug
    '''),
    "src/text_slug/truncate.py": _d('''
        def truncate_words(text: str, max_chars: int, ellipsis: str = "…") -> str:
            """按词截断，结果（含省略号）长度不超过 max_chars。"""
            text = " ".join(text.split())
            if len(text) <= max_chars:
                return text
            budget = max_chars - len(ellipsis)
            if budget <= 0:
                return ellipsis[:max_chars]
            cut = text[: budget + 1]
            space = cut.rfind(" ")
            head = cut[:space] if space > 0 else text[:budget]
            return head.rstrip(" ,.;:") + ellipsis
    '''),
    "src/text_slug/unique.py": _d('''
        from .slugify import slugify


        def unique_slug(text: str, existing: set[str], max_length: int = 60) -> str:
            """与已有 slug 重名时追加 -2、-3……，结果长度同样不超过 max_length。"""
            base = slugify(text, max_length)
            if base not in existing:
                return base
            n = 2
            while True:
                suffix = f"-{n}"
                candidate = base[: max_length - len(suffix)].rstrip("-") + suffix
                if candidate not in existing:
                    return candidate
                n += 1
    '''),
    "tests/test_slugify.py": _d('''
        from text_slug.slugify import slugify


        def test_basic():
            assert slugify("Hello, World!") == "hello-world"


        def test_collapse_separators():
            assert slugify("  a -- b __ c  ") == "a-b-c"


        def test_max_length_trims_dash():
            assert slugify("abc def ghi", max_length=4) == "abc"
    '''),
    "tests/test_truncate.py": _d('''
        from text_slug.truncate import truncate_words


        def test_short_text_unchanged():
            assert truncate_words("hello world", 20) == "hello world"


        def test_long_text_gets_ellipsis():
            out = truncate_words("the quick brown fox jumps over the lazy dog", 20)
            assert out.endswith("…")
            assert out.startswith("the quick")
    '''),
    "tests/test_unique.py": _d('''
        from text_slug.unique import unique_slug


        def test_unique_suffixes():
            assert unique_slug("My Post", set()) == "my-post"
            assert unique_slug("My Post", {"my-post"}) == "my-post-2"
            assert unique_slug("My Post", {"my-post", "my-post-2"}) == "my-post-3"
    '''),
}

TEXT_SLUG_BUGS = [
    {
        "id": "text_slug-accents_dropped",
        "mutations": [("src/text_slug/slugify.py", 'norm = unicodedata.normalize("NFKD", text)', "norm = text")],
        "issue": "带重音字母的文章标题生成的 slug 丢了字母：'Café Crème' 变成了 'caf-cr-me'，期望是 'cafe-creme'。",
        "hidden_tests": _d('''
            from text_slug.slugify import slugify


            def test_accents_transliterated():
                assert slugify("Café Crème") == "cafe-creme"
                assert slugify("Ångström Über") == "angstrom-uber"
        '''),
    },
    {
        "id": "text_slug-truncate_overflow",
        "mutations": [("src/text_slug/truncate.py", "    budget = max_chars - len(ellipsis)\n", "    budget = max_chars\n")],
        "issue": "列表页摘要溢出：truncate_words 返回的字符串比 max_chars 还长一个字符，前端按固定宽度显示时被截断。",
        "hidden_tests": _d('''
            from text_slug.truncate import truncate_words


            def test_result_within_limit():
                text = "the quick brown fox jumps over the lazy dog"
                for n in range(5, 40):
                    assert len(truncate_words(text, n)) <= n


            def test_word_boundary():
                assert truncate_words("alpha beta gamma delta", 12) == "alpha beta…"
        '''),
    },
    {
        "id": "text_slug-unique_too_long",
        "mutations": [
            ("src/text_slug/unique.py", '        candidate = base[: max_length - len(suffix)].rstrip("-") + suffix', "        candidate = base + suffix")
        ],
        "issue": "保存文章时报数据库错误：标题很长又重名时，追加 -2 后缀后的 slug 超过了 60 个字符的字段长度限制。",
        "hidden_tests": _d('''
            from text_slug.unique import unique_slug


            def test_suffix_respects_max_length():
                title = "a very long article title that keeps going and going and going forever"
                first = unique_slug(title, set())
                second = unique_slug(title, {first})
                assert len(first) <= 60 and len(second) <= 60
                assert second.endswith("-2") and second != first
        '''),
    },
]

# ---------------------------------------------------------------- 7. inventory_alloc
INVENTORY = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# inventory_alloc\n\n多仓库库存分配与订单预占。priority 数值越小越优先发货。\n",
    "src/inventory_alloc/__init__.py": "",
    "src/inventory_alloc/models.py": _d('''
        from dataclasses import dataclass, field


        class InsufficientStock(Exception):
            def __init__(self, sku: str, available: int, requested: int) -> None:
                super().__init__(f"{sku}: available {available}, requested {requested}")
                self.sku = sku
                self.available = available
                self.requested = requested


        @dataclass
        class Warehouse:
            name: str
            priority: int
            stock: dict[str, int]
            reserved: dict[str, int] = field(default_factory=dict)

            def available(self, sku: str) -> int:
                return self.stock.get(sku, 0) - self.reserved.get(sku, 0)
    '''),
    "src/inventory_alloc/allocator.py": _d('''
        from .models import InsufficientStock, Warehouse


        def allocate(order_lines: dict[str, int], warehouses: list[Warehouse]) -> dict[str, dict[str, int]]:
            """按仓库优先级（priority 小的先发）分配，返回 {仓库名: {sku: 数量}}；总库存不足时抛 InsufficientStock。"""
            plan: dict[str, dict[str, int]] = {}
            for sku, qty in order_lines.items():
                if qty <= 0:
                    raise ValueError(f"quantity must be positive: {sku}")
                remaining = qty
                for wh in sorted(warehouses, key=lambda w: w.priority):
                    take = min(remaining, wh.available(sku))
                    if take > 0:
                        plan.setdefault(wh.name, {})[sku] = take
                        remaining -= take
                    if remaining == 0:
                        break
                if remaining > 0:
                    raise InsufficientStock(sku, qty - remaining, qty)
            return plan
    '''),
    "src/inventory_alloc/service.py": _d('''
        from .allocator import allocate
        from .models import Warehouse


        class ReservationService:
            """订单库存预占；同一订单号重复预占是幂等的（支付回调可能重试）。"""

            def __init__(self, warehouses: list[Warehouse]) -> None:
                self.warehouses = {w.name: w for w in warehouses}
                self._reservations: dict[str, dict[str, dict[str, int]]] = {}

            def reserve(self, order_id: str, lines: dict[str, int]) -> dict[str, dict[str, int]]:
                if order_id in self._reservations:
                    return self._reservations[order_id]
                plan = allocate(lines, list(self.warehouses.values()))
                for wh_name, items in plan.items():
                    wh = self.warehouses[wh_name]
                    for sku, q in items.items():
                        wh.reserved[sku] = wh.reserved.get(sku, 0) + q
                self._reservations[order_id] = plan
                return plan

            def release(self, order_id: str) -> bool:
                plan = self._reservations.pop(order_id, None)
                if plan is None:
                    return False
                for wh_name, items in plan.items():
                    wh = self.warehouses[wh_name]
                    for sku, q in items.items():
                        wh.reserved[sku] -= q
                return True
    '''),
    "tests/test_allocator.py": _d('''
        import pytest

        from inventory_alloc.allocator import allocate
        from inventory_alloc.models import Warehouse


        def test_single_warehouse():
            wh = Warehouse("main", 1, {"apple": 5})
            assert allocate({"apple": 3}, [wh]) == {"main": {"apple": 3}}


        def test_split_uses_all_stock():
            a = Warehouse("a", 1, {"pen": 3})
            b = Warehouse("b", 2, {"pen": 2})
            assert allocate({"pen": 5}, [b, a]) == {"a": {"pen": 3}, "b": {"pen": 2}}


        def test_non_positive_qty():
            with pytest.raises(ValueError):
                allocate({"pen": 0}, [Warehouse("a", 1, {"pen": 1})])
    '''),
    "tests/test_service.py": _d('''
        from inventory_alloc.models import Warehouse
        from inventory_alloc.service import ReservationService


        def test_reserve_and_release():
            wh = Warehouse("main", 1, {"cup": 4})
            svc = ReservationService([wh])
            svc.reserve("o1", {"cup": 3})
            assert wh.available("cup") == 1
            assert svc.release("o1") is True
            assert wh.available("cup") == 4
            assert svc.release("o1") is False
    '''),
}

INVENTORY_BUGS = [
    {
        "id": "inventory-priority_reversed",
        "mutations": [("src/inventory_alloc/allocator.py", "key=lambda w: w.priority", "key=lambda w: -w.priority")],
        "issue": "仓储组反馈：订单都优先从备用仓（priority=5）发货了，主仓（priority=1）库存充足却没被用上。约定是 priority 数值越小越优先。",
        "hidden_tests": _d('''
            from inventory_alloc.allocator import allocate
            from inventory_alloc.models import Warehouse


            def test_lower_priority_number_first():
                main = Warehouse("main", 1, {"tea": 10})
                backup = Warehouse("backup", 5, {"tea": 10})
                assert allocate({"tea": 4}, [backup, main]) == {"main": {"tea": 4}}
        '''),
    },
    {
        "id": "inventory-insufficient_silent",
        "mutations": [
            ("src/inventory_alloc/allocator.py", "        if remaining > 0:\n            raise InsufficientStock(sku, qty - remaining, qty)\n", "")
        ],
        "issue": "出现超卖投诉：库存不足时下单没有报错，系统只预占了部分数量就返回成功了。库存不够应该直接失败。",
        "hidden_tests": _d('''
            import pytest

            from inventory_alloc.allocator import allocate
            from inventory_alloc.models import InsufficientStock, Warehouse
            from inventory_alloc.service import ReservationService


            def test_insufficient_raises():
                with pytest.raises(InsufficientStock):
                    allocate({"pen": 6}, [Warehouse("a", 1, {"pen": 3}), Warehouse("b", 2, {"pen": 2})])


            def test_failed_reserve_leaves_stock_untouched():
                wh = Warehouse("a", 1, {"pen": 2})
                svc = ReservationService([wh])
                with pytest.raises(InsufficientStock):
                    svc.reserve("o9", {"pen": 5})
                assert wh.available("pen") == 2
        '''),
    },
    {
        "id": "inventory-reserve_not_idempotent",
        "mutations": [
            ("src/inventory_alloc/service.py", "        if order_id in self._reservations:\n            return self._reservations[order_id]\n", "")
        ],
        "issue": "支付回调重试导致同一订单被重复预占：同一个订单号调用两次 reserve，可用库存被扣了两次。",
        "hidden_tests": _d('''
            from inventory_alloc.models import Warehouse
            from inventory_alloc.service import ReservationService


            def test_reserve_idempotent():
                wh = Warehouse("main", 1, {"cup": 10})
                svc = ReservationService([wh])
                first = svc.reserve("o1", {"cup": 3})
                second = svc.reserve("o1", {"cup": 3})
                assert first == second
                assert wh.available("cup") == 7
        '''),
    },
]

# ---------------------------------------------------------------- 8. ledger_report
LEDGER = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# ledger_report\n\n导入账单 CSV 并按分类汇总；金额四舍五入到分（ROUND_HALF_UP）。\n",
    "src/ledger_report/__init__.py": "",
    "src/ledger_report/money.py": _d('''
        from decimal import ROUND_HALF_UP, Decimal, InvalidOperation


        def parse_amount(text: str) -> Decimal:
            """支持千分位、货币符号与会计格式负数（括号表示负数）。"""
            cleaned = text.strip().replace(",", "").replace("¥", "")
            negative = cleaned.startswith("(") and cleaned.endswith(")")
            if negative:
                cleaned = cleaned[1:-1]
            try:
                value = Decimal(cleaned)
            except InvalidOperation as exc:
                raise ValueError(f"bad amount: {text!r}") from exc
            return -value if negative else value


        def round_cents(x: Decimal) -> Decimal:
            return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    '''),
    "src/ledger_report/report.py": _d('''
        import csv
        from collections import defaultdict
        from decimal import Decimal
        import io

        from .money import parse_amount, round_cents

        REQUIRED = ("date", "category", "amount")


        def load_rows(csv_text: str) -> list[dict]:
            if csv_text.startswith("\\ufeff"):
                csv_text = csv_text[1:]
            reader = csv.DictReader(io.StringIO(csv_text))
            missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
            if missing:
                raise ValueError(f"missing columns: {missing}")
            return [
                {
                    "date": r["date"].strip(),
                    "category": r["category"].strip().lower() or "uncategorized",
                    "amount": parse_amount(r["amount"]),
                }
                for r in reader
            ]


        def summarize(csv_text: str) -> dict[str, Decimal]:
            totals: dict[str, Decimal] = defaultdict(Decimal)
            for row in load_rows(csv_text):
                totals[row["category"]] += row["amount"]
            return {k: round_cents(v) for k, v in sorted(totals.items())}


        def net_total(csv_text: str) -> Decimal:
            return round_cents(sum((r["amount"] for r in load_rows(csv_text)), Decimal("0")))
    '''),
    "tests/test_report.py": _d('''
        from decimal import Decimal

        import pytest

        from ledger_report.report import net_total, summarize

        CSV = "date,category,amount\\n2026-12-01,Food,12.50\\n2026-12-02,food,7.50\\n2026-12-03,Rent,\\"1,200.00\\"\\n"


        def test_summarize_groups_case_insensitive():
            assert summarize(CSV) == {"food": Decimal("20.00"), "rent": Decimal("1200.00")}


        def test_net_total():
            assert net_total(CSV) == Decimal("1220.00")


        def test_missing_column():
            with pytest.raises(ValueError):
                summarize("date,amount\\n2026-12-01,1\\n")


        def test_blank_category():
            assert summarize("date,category,amount\\n2026-12-01,,3\\n") == {"uncategorized": Decimal("3.00")}
    '''),
    "tests/test_money.py": _d('''
        from decimal import Decimal

        import pytest

        from ledger_report.money import parse_amount, round_cents


        def test_parse_plain_and_symbol():
            assert parse_amount("¥1,234.50") == Decimal("1234.50")


        def test_parse_invalid():
            with pytest.raises(ValueError):
                parse_amount("abc")


        def test_round_simple():
            assert round_cents(Decimal("2.674")) == Decimal("2.67")
    '''),
    "tests/test_legacy_aliases.py": _d('''
        """历史遗留：分类别名合并需求 ISS-131 尚未开发，与当前任务无关。"""

        from decimal import Decimal

        from ledger_report.report import summarize


        def test_food_aliases_merged():
            csv_text = "date,category,amount\\n2026-12-01,Food,1\\n2026-12-02,Food & Drink,2\\n"
            assert summarize(csv_text) == {"food": Decimal("3.00")}
    '''),
}

LEDGER_BUGS = [
    {
        "id": "ledger-bom_header",
        "mutations": [("src/ledger_report/report.py", '    if csv_text.startswith("\\ufeff"):\n        csv_text = csv_text[1:]\n', "")],
        "issue": "财务从 Excel 导出的 CSV（UTF-8 带 BOM）上传后报错 missing columns: ['date']，同样内容手写的 CSV 可以正常导入。",
        "hidden_tests": _d('''
            from decimal import Decimal

            from ledger_report.report import summarize


            def test_bom_csv_imports():
                csv_text = "\\ufeffdate,category,amount\\n2026-12-01,Food,1.25\\n"
                assert summarize(csv_text) == {"food": Decimal("1.25")}
        '''),
    },
    {
        "id": "ledger-rounding_half_even",
        "mutations": [
            ("src/ledger_report/money.py", '    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)', '    return x.quantize(Decimal("0.01"))')
        ],
        "issue": "报表合计和财务手算对不上：某分类合计 2.665 元，按四舍五入应显示 2.67，报表显示成了 2.66。",
        "hidden_tests": _d('''
            from decimal import Decimal

            from ledger_report.money import round_cents
            from ledger_report.report import summarize


            def test_half_up():
                assert round_cents(Decimal("2.665")) == Decimal("2.67")
                assert round_cents(Decimal("0.125")) == Decimal("0.13")


            def test_summary_rounding():
                csv_text = "date,category,amount\\n2026-12-01,misc,1.3325\\n2026-12-02,misc,1.3325\\n"
                assert summarize(csv_text) == {"misc": Decimal("2.67")}
        '''),
    },
    {
        "id": "ledger-accounting_negative",
        "mutations": [
            ("src/ledger_report/money.py", "    negative = cleaned.startswith(\"(\") and cleaned.endswith(\")\")\n    if negative:\n        cleaned = cleaned[1:-1]\n", "    negative = False\n")
        ],
        "issue": "导入退款记录失败：会计格式的负数金额 (12.50) 报 bad amount，应该解析为 -12.50。",
        "hidden_tests": _d('''
            from decimal import Decimal

            from ledger_report.money import parse_amount
            from ledger_report.report import net_total


            def test_parentheses_negative():
                assert parse_amount("(12.50)") == Decimal("-12.50")
                assert parse_amount("(¥1,000.00)") == Decimal("-1000.00")


            def test_refund_in_total():
                csv_text = "date,category,amount\\n2026-12-01,food,20\\n2026-12-02,food,(5.50)\\n"
                assert net_total(csv_text) == Decimal("14.50")
        '''),
    },
]

# ---------------------------------------------------------------- 9. access_policy
ACCESS = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# access_policy\n\n角色继承 + 通配符权限 + deny 优先的访问控制。\n",
    "src/access_policy/__init__.py": "",
    "src/access_policy/roles.py": _d('''
        class Policy:
            """roles: {角色名: {"inherits": [...], "allow": [...], "deny": [...]}}，继承可以多层。"""

            def __init__(self, roles: dict[str, dict]) -> None:
                self.roles = roles

            def effective_roles(self, role: str) -> list[str]:
                seen: list[str] = []
                stack = [role]
                while stack:
                    r = stack.pop()
                    if r in seen:
                        continue
                    if r not in self.roles:
                        raise KeyError(f"unknown role: {r}")
                    seen.append(r)
                    stack.extend(self.roles[r].get("inherits", []))
                return seen
    '''),
    "src/access_policy/matcher.py": _d('''
        def perm_matches(pattern: str, perm: str) -> bool:
            """pattern 形如 'docs:read'、'docs:*' 或 '*'；资源名必须完全相同。"""
            if pattern == "*":
                return True
            p_res, _, p_act = pattern.partition(":")
            res, _, act = perm.partition(":")
            if p_res != res:
                return False
            return p_act == "*" or p_act == act
    '''),
    "src/access_policy/checker.py": _d('''
        from .matcher import perm_matches
        from .roles import Policy


        def is_allowed(policy: Policy, role: str, perm: str) -> bool:
            """任一生效角色（含继承来的）上的 deny 命中即拒绝；否则任一 allow 命中即允许。"""
            roles = policy.effective_roles(role)
            for r in roles:
                if any(perm_matches(p, perm) for p in policy.roles[r].get("deny", [])):
                    return False
            return any(perm_matches(p, perm) for r in roles for p in policy.roles[r].get("allow", []))
    '''),
    "tests/test_access.py": _d('''
        import pytest

        from access_policy.checker import is_allowed
        from access_policy.matcher import perm_matches
        from access_policy.roles import Policy

        POLICY = Policy(
            {
                "viewer": {"allow": ["docs:read"]},
                "editor": {"inherits": ["viewer"], "allow": ["docs:write"]},
                "guest": {"allow": ["docs:read"], "deny": ["docs:read"]},
            }
        )


        def test_direct_allow():
            assert is_allowed(POLICY, "viewer", "docs:read")
            assert not is_allowed(POLICY, "viewer", "docs:write")


        def test_single_level_inheritance():
            assert is_allowed(POLICY, "editor", "docs:read")


        def test_deny_beats_allow_same_role():
            assert not is_allowed(POLICY, "guest", "docs:read")


        def test_wildcards():
            assert perm_matches("docs:*", "docs:delete")
            assert perm_matches("*", "billing:read")
            assert not perm_matches("docs:read", "docs:write")


        def test_unknown_role():
            with pytest.raises(KeyError):
                is_allowed(POLICY, "nobody", "docs:read")
    '''),
    "tests/test_legacy_case.py": _d('''
        """历史遗留：角色名大小写不敏感需求 ISS-77 尚未开发，与当前任务无关。"""

        from access_policy.roles import Policy


        def test_role_names_case_insensitive():
            assert Policy({"admin": {}}).effective_roles("ADMIN") == ["admin"]
    '''),
}

ACCESS_BUGS = [
    {
        "id": "access-transitive_inheritance",
        "mutations": [
            (
                "src/access_policy/roles.py",
                "        seen: list[str] = []\n        stack = [role]\n        while stack:\n            r = stack.pop()\n            if r in seen:\n                continue\n            if r not in self.roles:\n                raise KeyError(f\"unknown role: {r}\")\n            seen.append(r)\n            stack.extend(self.roles[r].get(\"inherits\", []))\n        return seen",
                "        if role not in self.roles:\n            raise KeyError(f\"unknown role: {role}\")\n        return [role] + list(self.roles[role].get(\"inherits\", []))",
            )
        ],
        "issue": "权限配置是 admin 继承 editor、editor 继承 viewer，但 admin 账号没有 viewer 才有的 docs:read 权限。继承应该是多层传递的。",
        "hidden_tests": _d('''
            from access_policy.checker import is_allowed
            from access_policy.roles import Policy


            def test_multi_level_inheritance():
                p = Policy(
                    {
                        "viewer": {"allow": ["docs:read"]},
                        "editor": {"inherits": ["viewer"], "allow": ["docs:write"]},
                        "admin": {"inherits": ["editor"], "allow": ["users:*"]},
                    }
                )
                assert is_allowed(p, "admin", "docs:read")
                assert set(p.effective_roles("admin")) == {"admin", "editor", "viewer"}
        '''),
    },
    {
        "id": "access-wildcard_prefix",
        "mutations": [("src/access_policy/matcher.py", "    if p_res != res:\n", "    if not res.startswith(p_res):\n")],
        "issue": "安全审计发现越权：拥有 docs:* 权限的角色竟然可以执行 docs_admin:delete。通配符只应匹配同一资源下的动作。",
        "hidden_tests": _d('''
            from access_policy.matcher import perm_matches


            def test_wildcard_does_not_match_prefix_resource():
                assert not perm_matches("docs:*", "docs_admin:delete")
                assert not perm_matches("doc:read", "docs:read")
                assert perm_matches("docs:*", "docs:read")
        '''),
    },
    {
        "id": "access-inherited_deny",
        "mutations": [("src/access_policy/checker.py", "    for r in roles:\n        if any(", "    for r in roles[:1]:\n        if any(")],
        "issue": "父角色上的 deny 没有对子角色生效：editor 配置了 deny billing:*，继承 editor 的 contractor 仍然能访问 billing:read。",
        "hidden_tests": _d('''
            from access_policy.checker import is_allowed
            from access_policy.roles import Policy


            def test_inherited_deny_applies():
                p = Policy(
                    {
                        "editor": {"allow": ["docs:*"], "deny": ["billing:*"]},
                        "contractor": {"inherits": ["editor"], "allow": ["billing:read"]},
                    }
                )
                assert not is_allowed(p, "contractor", "billing:read")
                assert is_allowed(p, "contractor", "docs:write")
        '''),
    },
]

# ---------------------------------------------------------------- 10. retry_policy
RETRY = {
    "pyproject.toml": PYPROJECT,
    "README.md": "# retry_policy\n\n指数退避重试：可重试状态码、Retry-After、最大等待与最大尝试次数。\n",
    "src/retry_policy/__init__.py": "",
    "src/retry_policy/backoff.py": _d('''
        from dataclasses import dataclass
        import random


        @dataclass(frozen=True)
        class BackoffConfig:
            base_delay: float = 0.5
            multiplier: float = 2.0
            max_delay: float = 30.0
            jitter: float = 0.0  # 0~1，按比例随机缩短等待
            max_attempts: int = 5  # 包含第一次调用在内的总调用次数上限


        def compute_delay(cfg: BackoffConfig, attempt: int, rng: random.Random | None = None) -> float:
            """第 attempt 次调用失败后、下一次调用前的等待秒数（attempt 从 1 开始），不超过 max_delay。"""
            if attempt < 1:
                raise ValueError("attempt starts at 1")
            delay = min(cfg.max_delay, cfg.base_delay * (cfg.multiplier ** (attempt - 1)))
            if cfg.jitter:
                r = rng or random.Random()
                delay = delay * (1 - cfg.jitter) + r.random() * delay * cfg.jitter
            return delay
    '''),
    "src/retry_policy/policy.py": _d('''
        from .backoff import BackoffConfig, compute_delay

        RETRYABLE_STATUS = frozenset({429, 502, 503, 504})


        def should_retry(status: int, attempt: int, cfg: BackoffConfig) -> bool:
            """attempt 是已经完成的调用次数；总调用次数不超过 max_attempts。"""
            return status in RETRYABLE_STATUS and attempt < cfg.max_attempts


        def retry_after_seconds(headers: dict[str, str]) -> float | None:
            """读取 Retry-After（秒数形式）；HTTP 头部名大小写不敏感。"""
            lowered = {k.lower(): v for k, v in headers.items()}
            raw = lowered.get("retry-after")
            if raw is None:
                return None
            try:
                return float(raw)
            except ValueError:
                return None


        def next_delay(status: int, attempt: int, cfg: BackoffConfig, headers: dict | None = None, rng=None) -> float:
            ra = retry_after_seconds(headers or {})
            if ra is not None:
                return min(ra, cfg.max_delay)
            return compute_delay(cfg, attempt, rng)
    '''),
    "src/retry_policy/runner.py": _d('''
        import time

        from .backoff import BackoffConfig
        from .policy import next_delay, should_retry


        class RetryError(Exception):
            def __init__(self, status: int, attempts: int) -> None:
                super().__init__(f"gave up after {attempts} attempts, last status {status}")
                self.status = status
                self.attempts = attempts


        def call_with_retry(fn, cfg: BackoffConfig, sleep=time.sleep):
            """fn() 返回 (status, body, headers)；status < 400 视为成功。"""
            attempt = 1
            while True:
                status, body, headers = fn()
                if status < 400:
                    return body
                if not should_retry(status, attempt, cfg):
                    raise RetryError(status, attempt)
                sleep(next_delay(status, attempt, cfg, headers))
                attempt += 1
    '''),
    "tests/test_backoff.py": _d('''
        import random

        import pytest

        from retry_policy.backoff import BackoffConfig, compute_delay


        def test_exponential_growth():
            cfg = BackoffConfig()
            assert [compute_delay(cfg, a) for a in (1, 2, 3, 4)] == [0.5, 1.0, 2.0, 4.0]


        def test_jitter_bounds():
            cfg = BackoffConfig(jitter=0.5)
            for _ in range(50):
                d = compute_delay(cfg, 3, random.Random())
                assert 1.0 <= d <= 2.0


        def test_attempt_must_start_at_one():
            with pytest.raises(ValueError):
                compute_delay(BackoffConfig(), 0)
    '''),
    "tests/test_runner.py": _d('''
        import pytest

        from retry_policy.backoff import BackoffConfig
        from retry_policy.runner import RetryError, call_with_retry


        def _seq(*responses):
            it = iter(responses)
            return lambda: next(it)


        def test_succeeds_after_retries():
            sleeps = []
            fn = _seq((503, None, {}), (503, None, {}), (200, "ok", {}))
            assert call_with_retry(fn, BackoffConfig(), sleep=sleeps.append) == "ok"
            assert sleeps == [0.5, 1.0]


        def test_non_retryable_fails_fast():
            with pytest.raises(RetryError) as ei:
                call_with_retry(_seq((400, None, {})), BackoffConfig(), sleep=lambda s: None)
            assert ei.value.attempts == 1


        def test_retry_after_header():
            sleeps = []
            fn = _seq((429, None, {"Retry-After": "3"}), (200, "ok", {}))
            call_with_retry(fn, BackoffConfig(), sleep=sleeps.append)
            assert sleeps == [3.0]
    '''),
}

RETRY_BUGS = [
    {
        "id": "retry-max_delay_cap",
        "mutations": [
            (
                "src/retry_policy/backoff.py",
                "    delay = min(cfg.max_delay, cfg.base_delay * (cfg.multiplier ** (attempt - 1)))",
                "    delay = cfg.base_delay * (cfg.multiplier ** (attempt - 1))",
            )
        ],
        "issue": "批处理任务卡住很久：第 10 次重试前等待了 256 秒，配置的 max_delay=30 没有生效。",
        "hidden_tests": _d('''
            from retry_policy.backoff import BackoffConfig, compute_delay


            def test_delay_capped():
                cfg = BackoffConfig(max_attempts=20)
                assert compute_delay(cfg, 10) == 30.0
                assert max(compute_delay(cfg, a) for a in range(1, 20)) == 30.0
        '''),
    },
    {
        "id": "retry-retry_after_case",
        "mutations": [
            (
                "src/retry_policy/policy.py",
                '    lowered = {k.lower(): v for k, v in headers.items()}\n    raw = lowered.get("retry-after")',
                '    raw = headers.get("Retry-After")',
            )
        ],
        "issue": "上游网关返回 retry-after: 7（HTTP/2 头部名都是小写）时，客户端没有按 7 秒等待，而是按指数退避 0.5 秒就重试，被继续限流。",
        "hidden_tests": _d('''
            from retry_policy.backoff import BackoffConfig
            from retry_policy.runner import call_with_retry


            def test_lowercase_retry_after():
                sleeps = []
                responses = iter([(429, None, {"retry-after": "7"}), (200, "ok", {})])
                call_with_retry(lambda: next(responses), BackoffConfig(), sleep=sleeps.append)
                assert sleeps == [7.0]
        '''),
    },
    {
        "id": "retry-attempts_off_by_one",
        "mutations": [("src/retry_policy/policy.py", "return status in RETRYABLE_STATUS and attempt < cfg.max_attempts", "return status in RETRYABLE_STATUS and attempt <= cfg.max_attempts")],
        "issue": "配置 max_attempts=3，上游一直返回 503 时实际调用了 4 次。max_attempts 应该是包含第一次在内的总调用次数。",
        "hidden_tests": _d('''
            import pytest

            from retry_policy.backoff import BackoffConfig
            from retry_policy.runner import RetryError, call_with_retry


            def test_total_attempts_respected():
                calls = []

                def fn():
                    calls.append(1)
                    return (503, None, {})

                with pytest.raises(RetryError) as ei:
                    call_with_retry(fn, BackoffConfig(max_attempts=3), sleep=lambda s: None)
                assert len(calls) == 3
                assert ei.value.attempts == 3
        '''),
    },
]

PROJECTS_B = {
    "text_slug": (TEXT_SLUG, TEXT_SLUG_BUGS),
    "inventory_alloc": (INVENTORY, INVENTORY_BUGS),
    "ledger_report": (LEDGER, LEDGER_BUGS),
    "access_policy": (ACCESS, ACCESS_BUGS),
    "retry_policy": (RETRY, RETRY_BUGS),
}
