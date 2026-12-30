"""模拟一大群真人同时用 BitAgent，检查系统扛不扛得住、数据会不会乱。

每个虚拟用户都像真人一样：
- 用浏览器的方式登录（HttpOnly Cookie + 防伪校验头），陆续上线，不会同一秒全部涌进来；
- 页面开着时每 10 秒刷新一次概览和提醒（和前端完全一样）；
- 两次操作之间有思考 / 阅读时间（看补丁要更久），偶尔切项目、看设置、退出再登录、关掉页面离开；
- 开发者提任务（离线补丁，不调用真模型），大多改自己的文件，少数去改同一个公共文件（会撞车）；
- 维护者 / 所有者看待审批的补丁、读一会儿再通过或驳回，验收通过的去合并；
- 只读成员只是翻看。

结束后用管理员账号核对数据：没有卡住的任务、审批状态和投票对得上、没有 5xx。

用法（先启动 python -m loadtest.server）：
    .venv/Scripts/python.exe -m loadtest.crowd --users 150 --ramp 60 --duration 300
"""

from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import random
import secrets
import ssl
import statistics
import time
from typing import Any

import httpx

RUN_DIR = Path(__file__).resolve().parent / ".run"
# 每建一个客户端都加载一遍证书库会卡住整个模拟程序（Windows 上每次近 1 秒），大家共用一份
SSL_CTX = ssl.create_default_context()
SAMPLE_REPO_FILES = {
    "pyproject.toml": "[tool.pytest.ini_options]\npythonpath = ['src']\n",
    "src/calc.py": "def clamp_non_negative(val: float) -> float:\n    return val\n",
    "tests/test_calc.py": (
        "from calc import clamp_non_negative\n\n\n"
        "def test_positive() -> None:\n    assert clamp_non_negative(2.0) == 2.0\n"
    ),
}
API = "/api/v1"
# 业务上合理的拒绝：别人抢先审了（409）、状态已变（400）、点太快被限流（429）
EXPECTED = {
    "after_logout": {401},
    "decide": {409, 400},
    "merge": {400, 409},
    "create_task": {429},
}


# ---------------------------------------------------------------- 统计


@dataclass
class Stats:
    lat: dict[str, list[float]] = field(default_factory=lambda: defaultdict(list))
    codes: dict[str, dict[int, int]] = field(default_factory=lambda: defaultdict(lambda: defaultdict(int)))
    bad: list[str] = field(default_factory=list)
    online: int = 0
    peak_online: int = 0
    started: float = field(default_factory=time.monotonic)
    business: dict[str, int] = field(default_factory=lambda: defaultdict(int))

    def add(self, name: str, status: int, ms: float, detail: str = "") -> None:
        self.lat[name].append(ms)
        self.codes[name][status] += 1
        if status >= 500 or status == 0 or (status >= 400 and status not in EXPECTED.get(name, set())):
            if len(self.bad) < 60:
                self.bad.append(f"{name} → {status or '连接失败'} {detail[:160]}")


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, math.ceil(p / 100 * len(s)) - 1))
    return s[k]


# ---------------------------------------------------------------- 一个“人”


class Person:
    def __init__(self, base: str, username: str, password: str, roles: dict[str, str], stats: Stats, end_at: float):
        self.base, self.username, self.password = base, username, password
        self.roles = roles  # project_id -> role
        self.project = random.choice(list(roles))
        self.stats = stats
        self.end_at = end_at
        self.client: httpx.AsyncClient | None = None
        self.overview: dict[str, Any] = {}
        self.my_tasks: list[str] = []
        self.task_seq = 0
        # 有的人手快，有的人看得慢
        self.pace = random.uniform(0.6, 1.6)
        self.logged_in = False

    @property
    def role(self) -> str:
        return self.roles[self.project]

    def think(self, lo: float, hi: float) -> float:
        mid = math.sqrt(lo * hi)
        return max(lo, min(hi * 1.5, random.lognormvariate(math.log(mid), 0.5))) * self.pace

    async def call(self, name: str, method: str, path: str, **kw: Any) -> httpx.Response | None:
        assert self.client is not None
        headers = kw.pop("headers", {})
        if method != "GET":
            csrf = self.client.cookies.get("ba_csrf")
            if csrf:
                headers["X-CSRF-Token"] = csrf
        t = time.perf_counter()
        try:
            r = await self.client.request(method, path, headers=headers, **kw)
        except httpx.HTTPError as exc:
            self.stats.add(name, 0, (time.perf_counter() - t) * 1000, f"{exc.__class__.__name__}")
            return None
        if r.status_code == 401 and not self.logged_in:
            name = "after_logout"  # 刚点了退出，页面上还在路上的请求：浏览器里也会这样，不算错
        self.stats.add(name, r.status_code, (time.perf_counter() - t) * 1000, r.text if r.status_code >= 400 else "")
        return r

    # ---- 打开网页 / 登录

    async def open_site(self) -> bool:
        await self.call("auth_methods", "GET", f"{API}/auth/methods")
        await asyncio.sleep(self.think(2, 8))  # 输入账号密码
        r = await self.call("login", "POST", f"{API}/auth/login", json={"username": self.username, "password": self.password})
        if r is None or r.status_code != 200:
            return False
        self.logged_in = True
        await self.call("me", "GET", f"{API}/auth/me")
        await self.refresh()
        return True

    async def refresh(self) -> None:
        if not self.logged_in:
            return  # 已退出：页面停在登录页，不再刷新
        r = await self.call("overview", "GET", f"{API}/overview", params={"project_id": self.project})
        if r is not None and r.status_code == 200:
            self.overview = r.json()
        await self.call("notifications", "GET", f"{API}/notifications")

    async def page_poller(self, stop: asyncio.Event) -> None:
        """页面开着时，前端每 10 秒自动刷新。"""
        while not stop.is_set():
            try:
                await asyncio.wait_for(stop.wait(), timeout=10 + random.uniform(-0.5, 0.5))
            except asyncio.TimeoutError:
                await self.refresh()

    # ---- 具体操作

    async def open_task(self, task_id: str, read: tuple[float, float] = (3, 15)) -> dict[str, Any] | None:
        r = await self.call("task_detail", "GET", f"{API}/tasks/{task_id}")
        await asyncio.sleep(self.think(*read))
        return r.json() if r is not None and r.status_code == 200 else None

    async def create_task(self) -> None:
        await asyncio.sleep(self.think(10, 40))  # 写需求
        self.task_seq += 1
        n = f"{self.username}_{self.task_seq}"
        if random.random() < 0.12:
            # 改公共文件：多个人同时改，合并时可能撞车
            patch = {"src/calc.py": f"def clamp_non_negative(val: float) -> float:\n    # {n}\n    return max(0.0, val)\n"}
        else:
            patch = {f"src/lt_{n}.py": f"def feature_{n}() -> int:\n    return {self.task_seq}\n"}
        r = await self.call(
            "create_task", "POST", f"{API}/tasks",
            json={"project_id": self.project, "title": f"压测任务 {n}", "goal": "按需求调整代码，保持测试通过",
                  "auto_run_phase1": True, "run_in_background": True, "use_live_llm": False,
                  "offline_patch_override": patch},
        )
        if r is not None and r.status_code == 200:
            self.my_tasks.append(r.json()["task"]["task_id"])
            self.stats.business["提交任务"] += 1

    async def review_one(self) -> None:
        pending = [
            a for a in self.overview.get("approvals", [])
            if a.get("status") == "PENDING" and (a.get("review") or {}).get("viewer", {}).get("can_review")
        ]
        if not pending:
            await self.browse()
            return
        a = random.choice(pending)
        await self.open_task(a["task_id"], read=(8, 40))  # 认真读补丁
        approve = random.random() < 0.85
        r = await self.call(
            "decide", "POST", f"{API}/approvals/{a['approval_id']}/decide",
            json={"expected_version": a["version"], "decision": "APPROVED" if approve else "REJECTED",
                  "comment": "看过了，可以" if approve else "命名不清楚，请再改改",
                  "background": True},  # 和网页一样：批准后验收在后台跑
        )
        if r is not None:
            self.stats.business["审批-" + ("通过" if approve else "驳回") + ("" if r.status_code == 200 else f"-{r.status_code}")] += 1
        await self.refresh()

    async def merge_one(self) -> None:
        done = [t for t in self.overview.get("tasks", []) if t.get("status") == "SUCCEEDED"
                and not (t.get("merge_result") or {}).get("merged")]
        if not done:
            await self.browse()
            return
        t = random.choice(done)
        await self.open_task(t["task_id"], read=(3, 10))
        r = await self.call("merge", "POST", f"{API}/tasks/{t['task_id']}/merge", json={"target_branch": "main"})
        if r is not None:
            self.stats.business["合并" + ("" if r.status_code == 200 else f"-{r.status_code}")] += 1

    async def browse(self) -> None:
        tasks = self.overview.get("tasks", [])
        if tasks:
            await self.open_task(random.choice(tasks[:20])["task_id"])
        else:
            await asyncio.sleep(self.think(3, 10))

    async def side_trip(self) -> None:
        roll = random.random()
        if roll < 0.4:
            await self.call("notif_settings", "GET", f"{API}/me/notification-settings")
        elif roll < 0.7 and len(self.roles) > 1:
            self.project = random.choice([p for p in self.roles if p != self.project])
            await self.refresh()
        else:
            unread = [n["notification_id"] for n in (await self._notifs()) if not n.get("read_at")]
            if unread:
                await self.call("notif_read", "POST", f"{API}/notifications/read", json={"ids": unread[:5]})
        await asyncio.sleep(self.think(2, 8))

    async def _notifs(self) -> list[dict[str, Any]]:
        r = await self.call("notifications", "GET", f"{API}/notifications")
        return r.json().get("items", []) if r is not None and r.status_code == 200 else []

    async def relogin(self) -> None:
        self.logged_in = False
        await self.call("logout", "POST", f"{API}/auth/logout")
        assert self.client is not None
        self.client.cookies.clear()
        await asyncio.sleep(self.think(5, 30))
        await self.open_site()

    # ---- 一次“上班”

    async def live(self) -> None:
        async with httpx.AsyncClient(base_url=self.base, timeout=60.0, verify=SSL_CTX) as client:
            self.client = client
            if not await self.open_site():
                return
            self.stats.online += 1
            self.stats.peak_online = max(self.stats.peak_online, self.stats.online)
            stop = asyncio.Event()
            poller = asyncio.create_task(self.page_poller(stop))
            try:
                while time.monotonic() < self.end_at:
                    if random.random() < 0.004:  # 关掉页面走人
                        break
                    await self.act()
                    await asyncio.sleep(self.think(2, 12))
            finally:
                stop.set()
                await poller
                self.stats.online -= 1

    async def act(self) -> None:
        role = self.role
        weights: list[tuple[float, Any]]
        if role == "developer":
            weights = [(30, self.browse), (14, self.create_task), (8, self.side_trip), (2, self.relogin), (20, self._idle)]
        elif role in ("maintainer", "owner"):
            weights = [(36, self.review_one), (14, self.merge_one), (18, self.browse), (6, self.create_task),
                       (6, self.side_trip), (1, self.relogin), (12, self._idle)]
        else:
            weights = [(55, self.browse), (8, self.side_trip), (2, self.relogin), (30, self._idle)]
        total = sum(w for w, _ in weights)
        roll = random.uniform(0, total)
        for w, fn in weights:
            roll -= w
            if roll <= 0:
                await fn()
                return

    async def _idle(self) -> None:
        await asyncio.sleep(self.think(5, 30))  # 去开会 / 看别的东西，页面还开着


# ---------------------------------------------------------------- 准备数据


async def setup(base: str, users: int, projects: int) -> tuple[str, list[tuple[str, dict[str, str]]], dict[str, Any]]:
    admin = json.loads((RUN_DIR / "admin.json").read_text(encoding="utf-8"))
    password = secrets.token_urlsafe(14)
    tag = secrets.token_hex(2)  # 每次运行的项目和账号加个前缀，不重启后端也能连续压
    (RUN_DIR / "crowd.json").write_text(json.dumps({"password": password}), encoding="utf-8")
    async with httpx.AsyncClient(base_url=base, timeout=120.0, verify=SSL_CTX) as c:
        r = await c.post(f"{API}/auth/login", json={"username": admin["username"], "password": admin["password"], "token_in_body": True})
        r.raise_for_status()
        h = {"Authorization": f"Bearer {r.json()['token']}"}
        c.cookies.clear()
        pids = []
        for i in range(1, projects + 1):
            pid = f"lt_{tag}_p{i}"
            r = await c.post(f"{API}/projects", headers=h, json={"project_id": pid, "name": f"压测项目 {i}", "seed_files": SAMPLE_REPO_FILES})
            r.raise_for_status()
            # 预算放宽，压测不因 Token 预算被挡
            await c.patch(f"{API}/projects/{pid}/settings", headers=h, json={"daily_token_budget": 50_000_000})
            pids.append(pid)

        people: list[tuple[str, dict[str, str]]] = []
        roll_roles = ["developer"] * 55 + ["maintainer"] * 20 + ["owner"] * 5 + ["viewer"] * 20
        sem = asyncio.Semaphore(6)

        async def add(uid: str, pid: str, role: str, first: bool = True) -> None:
            body = {"user_id": uid, "username": uid, "display_name": uid, "role": role}
            if first:
                body["initial_password"] = password  # 只有新建账号时设初始密码
            async with sem:
                r = await c.post(f"{API}/projects/{pid}/members", headers=h, json=body)
                if r.status_code != 200:
                    raise RuntimeError(f"加成员失败 {uid}@{pid}: {r.status_code} {r.text[:200]}")

        jobs = []
        for i in range(users):
            uid = f"lt_{tag}_u{i:04d}"
            home = pids[i % len(pids)]
            roles = {home: random.choice(roll_roles)}
            if random.random() < 0.3 and len(pids) > 1:
                roles[random.choice([p for p in pids if p != home])] = random.choice(roll_roles)
            people.append((uid, roles))
        # 先把每个人加进主项目（会建账号设密码），再加第二个项目
        for uid, roles in people:
            jobs.append(add(uid, next(iter(roles)), next(iter(roles.values()))))
        await asyncio.gather(*jobs)
        await asyncio.gather(*[add(uid, pid, role, False) for uid, roles in people for pid, role in list(roles.items())[1:]])

        # 第一个项目：改 src/ 下的代码要两位维护者 / 所有者同意
        approvers = [uid for uid, roles in people if roles.get(pids[0]) in ("maintainer", "owner")]
        if len(approvers) >= 3:
            r = await c.post(f"{API}/projects/{pids[0]}/approval-rules", headers=h,
                             json={"pattern": "src/**", "approver_ids": approvers[:12], "required_approvals": 2})
            if r.status_code != 200:
                print("加审批规则失败：", r.status_code, r.text[:200])
    return password, people, {"pids": pids, "admin_headers": h}


# ---------------------------------------------------------------- 事后核对


async def verify(base: str, ctx: dict[str, Any], drain: float) -> list[str]:
    problems: list[str] = []
    h = ctx["admin_headers"]
    deadline = time.monotonic() + drain
    async with httpx.AsyncClient(base_url=base, timeout=120.0, verify=SSL_CTX) as c:
        while True:
            busy = []
            data = {}
            for pid in ctx["pids"]:
                r = await c.get(f"{API}/overview", headers=h, params={"project_id": pid})
                if r.status_code != 200:
                    problems.append(f"核对时读不到 {pid}：{r.status_code}")
                    return problems
                data[pid] = r.json()
                busy += [t for t in data[pid]["tasks"] if t["status"] in ("QUEUED", "RUNNING", "RESUMING", "VERIFYING")]
            if not busy or time.monotonic() > deadline:
                break
            await asyncio.sleep(3)
        for t in busy:
            problems.append(f"任务卡在 {t['status']}：{t['task_id']}（{t['title']}）")
        for pid, d in data.items():
            tasks = {t["task_id"]: t for t in d["tasks"]}
            for a in d["approvals"]:
                rv = a.get("review") or {}
                votes = rv.get("votes", [])
                if a["status"] == "APPROVED" and not rv.get("satisfied"):
                    problems.append(f"{a['approval_id']} 票数不够却已通过：{rv.get('requirements')}")
                if len({v["reviewer_id"] for v in votes}) != len(votes):
                    problems.append(f"{a['approval_id']} 同一个人投了两次")
                if any(v["reviewer_id"] == a["proposer_id"] for v in votes):
                    problems.append(f"{a['approval_id']} 出现自己审自己")
                if a["task_id"] not in tasks:
                    problems.append(f"{a['approval_id']} 对应的任务不见了")
            pend = {}
            for a in d["approvals"]:
                if a["status"] == "PENDING":
                    pend[a["task_id"]] = pend.get(a["task_id"], 0) + 1
            problems += [f"任务 {tid} 同时有 {n} 个待审补丁" for tid, n in pend.items() if n > 1]
    return problems


# ---------------------------------------------------------------- 主程序


def report(stats: Stats, elapsed: float, problems: list[str], args: argparse.Namespace, out: Path) -> None:
    total = sum(len(v) for v in stats.lat.values())
    errors = sum(n for codes in stats.codes.values() for c, n in codes.items() if c >= 500 or c == 0)
    print()
    print(f"== 压测结果：{args.users} 人，{args.ramp}s 内陆续上线，持续 {args.duration}s，最多同时在线 {stats.peak_online} 人 ==")
    print(f"总请求 {total}，平均 {total / max(elapsed, 1):.1f} 次/秒，服务器错误（5xx/连不上）{errors}")
    print(f"{'接口':<16}{'次数':>7}{'中位':>9}{'P95':>9}{'P99':>9}{'最慢':>9}  状态码")
    rows = []
    for name in sorted(stats.lat, key=lambda n: -len(stats.lat[n])):
        v = stats.lat[name]
        codes = " ".join(f"{c}×{n}" for c, n in sorted(stats.codes[name].items()))
        print(f"{name:<16}{len(v):>7}{statistics.median(v):>8.0f}ms{pct(v, 95):>7.0f}ms{pct(v, 99):>7.0f}ms{max(v):>7.0f}ms  {codes}")
        rows.append({"name": name, "count": len(v), "p50": statistics.median(v), "p95": pct(v, 95), "p99": pct(v, 99),
                     "max": max(v), "codes": dict(stats.codes[name])})
    print("业务动作：", "，".join(f"{k} {v}" for k, v in sorted(stats.business.items())) or "无")
    if stats.bad:
        print(f"不正常的响应（最多列 60 条）：")
        for b in stats.bad:
            print("  ", b)
    print("数据核对：", "全部正常" if not problems else f"{len(problems)} 个问题")
    for p in problems[:40]:
        print("  ", p)
    out.write_text(json.dumps({"args": vars(args), "elapsed": elapsed, "peak_online": stats.peak_online, "total": total,
                               "errors": errors, "endpoints": rows, "business": stats.business, "bad": stats.bad,
                               "problems": problems}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"详细结果：{out}")


async def amain(args: argparse.Namespace) -> None:
    random.seed(args.seed)
    admin = json.loads((RUN_DIR / "admin.json").read_text(encoding="utf-8"))
    base = admin["base"]
    t0 = time.monotonic()
    password, people, ctx = await setup(base, args.users, args.projects)
    print(f"准备好了：{len(ctx['pids'])} 个项目、{len(people)} 个账号（用时 {time.monotonic() - t0:.0f}s），开始模拟……", flush=True)

    stats = Stats()
    start = time.monotonic()
    end_at = start + args.duration

    async def arrive(i: int, uid: str, roles: dict[str, str]) -> None:
        # 上班高峰：大多数人在前段时间里陆续打开页面
        await asyncio.sleep(args.ramp * random.betavariate(1.4, 2.2))
        p = Person(base, uid, password, roles, stats, end_at)
        await p.live()
        # 早走的人，有一部分过一会儿又回来
        if time.monotonic() < end_at - 30 and random.random() < 0.5:
            await asyncio.sleep(random.uniform(10, 60))
            await Person(base, uid, password, roles, stats, end_at).live()

    async def ticker() -> None:
        while time.monotonic() < end_at:
            await asyncio.sleep(15)
            total = sum(len(v) for v in stats.lat.values())
            err = sum(n for codes in stats.codes.values() for c, n in codes.items() if c >= 500 or c == 0)
            print(f"  {time.monotonic() - start:>4.0f}s 在线 {stats.online:>4}  请求 {total:>6}  5xx/连不上 {err}", flush=True)

    tick = asyncio.create_task(ticker())
    await asyncio.gather(*[arrive(i, uid, roles) for i, (uid, roles) in enumerate(people)])
    tick.cancel()
    elapsed = time.monotonic() - start
    print("模拟结束，等后台任务跑完后核对数据……", flush=True)
    problems = await verify(base, ctx, drain=args.drain)
    report(stats, elapsed, problems, args, RUN_DIR / f"result_{int(time.time())}.json")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--users", type=int, default=150)
    ap.add_argument("--projects", type=int, default=3)
    ap.add_argument("--ramp", type=float, default=60)
    ap.add_argument("--duration", type=float, default=300)
    ap.add_argument("--drain", type=float, default=120, help="结束后最多等多久让后台任务跑完")
    ap.add_argument("--seed", type=int, default=7)
    asyncio.run(amain(ap.parse_args()))


if __name__ == "__main__":
    main()
