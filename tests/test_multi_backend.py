"""多台后端、多个人在同一瞬间操作：SQLite 同一时刻只有一个写入者，很多先查后写的漏洞要在 PostgreSQL 上才看得出来。

默认在 SQLite 上跑；设 BITAGENT_TEST_PG 后整套测试（含这里）改用 PostgreSQL，见 conftest.py。
"""

from __future__ import annotations

from datetime import datetime, timedelta
import os
from pathlib import Path
import threading
import time
from typing import Any, Callable

import pytest

from bit_agent.cloud import nudges, task_links
from bit_agent.cloud.db import MIGRATIONS, CloudStore
from bit_agent.cloud.maintenance import Maintenance
from tests.test_rbac_worktree_and_relay import _bootstrap, _login, _offline_task

ON_PG = bool(os.getenv("BITAGENT_TEST_PG", "").strip())
ROUNDS = 6
PID = "proj_relay"


def _race(*fns: Callable[[], Any]) -> list[Any]:
    """同时放行，返回各自的结果；抛出的异常原样放在结果里。"""
    gate, out = threading.Barrier(len(fns)), [None] * len(fns)

    def run(i: int, fn: Callable[[], Any]) -> None:
        gate.wait()
        try:
            out[i] = fn()
        except Exception as exc:  # noqa: BLE001
            out[i] = exc

    ts = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
    for t in ts:
        t.start()
    for t in ts:
        t.join(60)
    return out


def _store(tmp_path: Path, name: str) -> CloudStore:
    return CloudStore(database_url=f"sqlite:///{(tmp_path / name).as_posix()}")


def test_backends_starting_together_build_one_schema(tmp_path: Path) -> None:
    for i in range(3):
        got = _race(*[lambda i=i: _store(tmp_path, f"boot{i}.db") for _ in range(4)])
        assert not [g for g in got if isinstance(g, Exception)], got
        assert {g.schema_version() for g in got} == {MIGRATIONS[-1][0]}
        for g in got:
            g.close()


def test_same_row_written_at_once_never_errors(tmp_path: Path) -> None:
    store = _store(tmp_path, "upsert.db")
    for i in range(ROUNDS):
        u, p = f"u{i}", f"p{i}"
        for fn in (
            lambda: store.upsert_user(u, u, "同一个人"),
            lambda: store.set_password_hash(u, "x"),
            lambda: store.update_profile(u, email_enabled=0),
            lambda: store.upsert_project(project_id=p, name="同一个项目", repo_path="r"),
            lambda: store.set_project_member(p, u, "developer"),
            lambda: store.set_project_source_token(p, "t"),
        ):
            got = _race(fn, fn, fn, fn)
            assert not [g for g in got if isinstance(g, Exception)], got
        assert store.get_member_role(p, u) == "developer"
        assert not int(store.get_profile(u)["email_enabled"])


def test_only_one_first_admin(tmp_path: Path) -> None:
    for i in range(ROUNDS):
        store = _store(tmp_path, f"first{i}.db")
        got = _race(*[lambda n=n: store.create_first_admin(n, n, n) for n in ("ann", "ben", "cat")])
        assert sorted(map(str, got)) == ["False", "False", "True"]
        assert store.count_active_admins() == 1
        store.close()


def test_admins_and_owners_cannot_remove_each_other_at_once(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "mutual.db", start_maintenance=False)
    try:
        store = client.app.state.store
        a, b = "carol_owner", "bob_maintainer"
        admin, members = "/api/v1/admin/users", f"/api/v1/projects/{PID}/members"
        for _ in range(ROUNDS):
            for u in (a, b):
                store.set_user_disabled(u, False)
                store.set_user_admin(u, True)
                store.set_project_member(PID, u, "owner")
                h[u] = _login(client, u)
            codes = [r.status_code for r in _race(
                lambda: client.post(f"{admin}/{b}/admin", headers=h[a], json={"is_admin": False}),
                lambda: client.post(f"{admin}/{a}/admin", headers=h[b], json={"is_admin": False}),
            )]
            assert store.count_active_admins() == 1, codes
            for u in (a, b):
                store.set_user_admin(u, True)
            _race(
                lambda: client.patch(f"{members}/{b}", headers=h[a], json={"role": "developer"}),
                lambda: client.patch(f"{members}/{a}", headers=h[b], json={"role": "developer"}),
            )
            assert "owner" in {store.get_member_role(PID, u) for u in (a, b)}, "项目没有所有者了"
            for u in (a, b):
                store.set_project_member(PID, u, "owner")
            _race(
                lambda: client.delete(f"{members}/{b}", headers=h[a]),
                lambda: client.delete(f"{members}/{a}", headers=h[b]),
            )
            assert "owner" in {store.get_member_role(PID, u) for u in (a, b)}, "项目没有所有者了"
            _race(
                lambda: client.post(f"{admin}/{b}/disable", headers=h[a]),
                lambda: client.post(f"{admin}/{a}/disable", headers=h[b]),
            )
            assert store.count_active_admins() >= 1
    finally:
        client.__exit__(None, None, None)


def test_dependencies_edited_at_once_never_form_a_circle(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "circle.db", start_maintenance=False)
    try:
        store = client.app.state.store
        a, b = (_offline_task(client, h["alice_dev"], t)["task"]["task_id"] for t in ("先做", "后做"))
        for _ in range(ROUNDS):
            task_links.set_deps(store, PID, a, [])
            task_links.set_deps(store, PID, b, [])
            got = _race(lambda: task_links.set_deps(store, PID, a, [b]), lambda: task_links.set_deps(store, PID, b, [a]))
            assert sum(isinstance(g, ValueError) for g in got) == 1, got
            same = _race(*[lambda: task_links.set_deps(store, PID, a, []) for _ in range(3)])
            assert not [g for g in same if isinstance(g, Exception)], same
    finally:
        client.__exit__(None, None, None)


def test_nudges_go_out_once_with_many_backends(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client, h = _bootstrap(tmp_path, "nudge.db", start_maintenance=False)
    try:
        store = client.app.state.store
        t = _offline_task(client, h["alice_dev"], "等人审批")["task"]
        old = (datetime.now().astimezone() - timedelta(days=5)).isoformat()
        with store.session() as db:
            db.execute("UPDATE patch_approvals SET created_at = ? WHERE task_id = ?", (old, t["task_id"]))
            db.execute("UPDATE agent_tasks SET updated_at = ? WHERE task_id = ?", (old, t["task_id"]))
            db.execute("UPDATE task_events SET created_at = ? WHERE task_id = ?", (old, t["task_id"]))
        monday = datetime(2026, 12, 21, 10, 0).astimezone()
        real = nudges.auto
        monkeypatch.setattr(nudges, "auto", lambda s, **_: real(s, now=max(monday, datetime.now().astimezone().replace(
            year=2027, month=1, day=4, hour=10))))
        backends = [Maintenance(store, client.app.state.orchestrator) for _ in range(4)]
        sent = [n for n in _race(*[m.nudge for m in backends])]
        assert sum(1 for n in sent if n) == 1, sent
        with store.session() as db:
            rows = db.fetchall("SELECT user_id FROM notifications WHERE kind = 'nudge'")
        assert len(rows) == len({r["user_id"] for r in rows}) > 0

        # 手动催也一样：连点几下只发一轮
        with store.session() as db:
            db.execute("DELETE FROM notifications WHERE kind = 'nudge'")
        task = store.get_task(t["task_id"])
        got = _race(*[lambda: nudges.manual(store, task, user_id="alice_dev") for _ in range(4)])
        assert sum(isinstance(g, list) for g in got) == 1, got
    finally:
        client.__exit__(None, None, None)


def test_every_project_setting_can_be_saved(tmp_path: Path) -> None:
    """每个设置项都真的存一遍：布尔值写进整数列，PostgreSQL 上曾经直接报 500。"""
    client, h = _bootstrap(tmp_path, "allsettings.db", start_maintenance=False)
    try:
        want = {"name": "新名字", "daily_token_budget": 600_000, "max_steps_per_task": 30, "task_token_budget": 200_000,
                "allow_test_edits": True, "merge_freeze": "上线前封版", "test_command": "python -m pytest -q"}
        for k, v in want.items():
            r = client.patch(f"/api/v1/projects/{PID}/settings", headers=h["carol_owner"], json={k: v})
            assert r.status_code == 200, (k, r.text)
        proj = client.app.state.store.get_project(PID)
        assert {k: type(v)(proj[k]) for k, v in want.items()} == want
    finally:
        client.__exit__(None, None, None)


@pytest.mark.skipif(not ON_PG, reason="只对 PostgreSQL 有意义")
def test_database_restart_does_not_break_the_next_requests(tmp_path: Path) -> None:
    import psycopg

    client, h = _bootstrap(tmp_path, "restart.db", start_maintenance=False)
    try:
        me = lambda: client.get("/api/v1/auth/me", headers=h["alice_dev"]).status_code  # noqa: E731
        assert _race(*[me] * 8) == [200] * 8
        store = client.app.state.store
        with store.session() as db:
            schema = db.fetchone("SELECT current_schema() AS s")["s"]
        with psycopg.connect(os.environ["BITAGENT_TEST_PG"], autocommit=True) as conn:
            # 数据库重启、主备切换时，连接池里的旧连接全部失效
            killed = conn.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s", (schema,)).fetchall()
        assert len(killed) >= 2
        began = time.monotonic()
        assert _race(*[me] * 12) == [200] * 12
        assert [me() for _ in range(6)] == [200] * 6
        assert time.monotonic() - began < 8, "旧连接把请求拖住了"
    finally:
        client.__exit__(None, None, None)
