"""平台管理员：停用/启用账号、重置密码、管理员增减；以及数据库升级。"""

from __future__ import annotations

import os
from pathlib import Path
import sqlite3

from bit_agent.cloud.db import MIGRATIONS, CloudStore
from tests.test_rbac_worktree_and_relay import PW, _bootstrap, _login, _offline_task

A = "/api/v1/admin/users"


def _users(client, headers) -> dict[str, dict]:
    r = client.get(A, headers=headers)
    assert r.status_code == 200, r.text
    return {u["user_id"]: u for u in r.json()["items"]}


def test_old_database_is_upgraded_in_place(tmp_path: Path) -> None:
    url = os.getenv("BITAGENT_TEST_PG", "").strip()
    path = tmp_path / "old.db"
    db_url = f"sqlite:///{path.as_posix()}"
    if url:
        import psycopg

        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("DROP SCHEMA IF EXISTS t_old CASCADE")
            conn.execute("CREATE SCHEMA t_old")
        db_url = f"{url}?options=-csearch_path%3Dt_old"
        con = psycopg.connect(db_url)
    else:
        con = sqlite3.connect(path)
    # 模拟升级前的旧库：users 没有 is_admin / disabled_at，projects 没有 budget_day，也没有升级记录表
    con.execute("CREATE TABLE users (user_id TEXT PRIMARY KEY, username TEXT NOT NULL UNIQUE, display_name TEXT NOT NULL, created_at TEXT NOT NULL)")
    con.execute("INSERT INTO users VALUES ('old_user', 'old_user', 'Old', '2025-01-01')")
    con.execute(
        "CREATE TABLE projects (project_id TEXT PRIMARY KEY, name TEXT NOT NULL, repo_path TEXT NOT NULL, "
        "default_branch TEXT NOT NULL DEFAULT 'main', daily_token_budget INTEGER NOT NULL DEFAULT 0, "
        "tokens_used_today INTEGER NOT NULL DEFAULT 0, max_steps_per_task INTEGER NOT NULL DEFAULT 20, created_at TEXT NOT NULL)"
    )
    con.commit()
    con.close()

    store = CloudStore(database_url=db_url)
    assert store.schema_version() == MIGRATIONS[-1][0]
    with store.session() as db:
        db.fetchall("SELECT is_admin, disabled_at FROM users")  # 缺列会直接报错
        db.fetchall("SELECT budget_day FROM projects")
    u = store.get_user("old_user")
    assert u and int(u["is_admin"]) == 0 and u["disabled_at"] is None
    # 再跑一遍什么都不做
    assert store.apply_migrations() == []


def test_disable_account_cuts_access_everywhere(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "admin_disable.db")
    try:
        carol, bob = h["carol_owner"], h["bob_maintainer"]
        # 非管理员不能管账号、不能新建项目
        assert client.get(A, headers=bob).status_code == 403
        assert client.post("/api/v1/projects", headers=h["alice_dev"], json={"project_id": "p2", "name": "P2"}).status_code == 403
        me = client.get("/api/v1/auth/me", headers=carol).json()["user"]
        assert me["is_admin"] is True and "password_hash" not in me

        client.post(
            "/api/v1/projects/proj_relay/approval-rules",
            headers=carol,
            json={"pattern": "src/", "approver_ids": ["bob_maintainer", "erin_dev"], "required_approvals": 2},
        )
        assert client.post(f"{A}/carol_owner/disable", headers=carol).status_code == 400  # 不能停用自己

        r = client.post(f"{A}/bob_maintainer/disable", headers=carol)
        assert r.status_code == 200 and _users(client, carol)["bob_maintainer"]["disabled"] is True
        # 已登录的令牌立即失效，再登录被拒
        assert client.get("/api/v1/auth/me", headers=bob).status_code == 401
        r = client.post("/api/v1/auth/login", json={"username": "bob_maintainer", "password": PW})
        assert r.status_code == 403 and "停用" in r.json()["detail"]
        store = client.app.state.store
        assert store.get_member_role("proj_relay", "bob_maintainer") is None

        # 成员列表标出已停用；新补丁不再提醒他，指定了他的规则显示凑不齐
        members = {m["user_id"]: m for m in store.list_project_members("proj_relay")}
        assert int(members["bob_maintainer"]["disabled"]) == 1
        created = _offline_task(client, h["alice_dev"], "停用后的审批")
        assert not [n for n in store.list_notifications("bob_maintainer") if n["kind"] == "review_requested"]
        detail = client.get(f"/api/v1/tasks/{created['task']['task_id']}", headers=carol).json()
        req = detail["approvals"][0]["review"]["requirements"][0]
        assert req["pattern"] == "src/" and req["unreachable"] is True

        # 启用后恢复
        assert client.post(f"{A}/bob_maintainer/enable", headers=carol).status_code == 200
        assert client.post("/api/v1/auth/login", json={"username": "bob_maintainer", "password": PW}).status_code == 200
        assert store.get_member_role("proj_relay", "bob_maintainer") == "maintainer"

        actions = [a["action"] for a in client.get("/api/v1/admin/audit", headers=carol).json()["items"]]
        assert actions[:2] == ["user_enable", "user_disable"]
    finally:
        client.__exit__(None, None, None)


def test_admin_grant_and_password_reset(tmp_path: Path) -> None:
    client, h = _bootstrap(tmp_path, "admin_pw.db")
    try:
        carol = h["carol_owner"]
        assert client.post(f"{A}/carol_owner/admin", headers=carol, json={"is_admin": False}).status_code == 400
        assert client.post(f"{A}/bob_maintainer/admin", headers=carol, json={"is_admin": True}).status_code == 200
        bob = h["bob_maintainer"]
        assert client.get(A, headers=bob).status_code == 200
        # 新管理员可以取消别人的管理员身份
        assert client.post(f"{A}/carol_owner/admin", headers=bob, json={"is_admin": False}).status_code == 200
        assert client.get(A, headers=carol).status_code == 403

        # 重置密码：旧登录失效，新密码可用
        old = h["alice_dev"]
        r = client.post(f"{A}/alice_dev/password", headers=bob, json={"new_password": "brand-new-pass-9"})
        assert r.status_code == 200, r.text
        assert client.get("/api/v1/auth/me", headers=old).status_code == 401
        assert client.post("/api/v1/auth/login", json={"username": "alice_dev", "password": PW}).status_code == 401
        assert client.post("/api/v1/auth/login", json={"username": "alice_dev", "password": "brand-new-pass-9"}).status_code == 200

        # 公司账号不能在这里重置密码
        client.app.state.store.upsert_user("sso_user", "sso_user", "SSO")
        client.app.state.store.set_password_hash("sso_user", "!sso")
        assert client.post(f"{A}/sso_user/password", headers=bob, json={"new_password": "x" * 10}).status_code == 400
        assert _users(client, bob)["sso_user"]["auth_source"] == "sso"
        assert client.post(f"{A}/nobody/disable", headers=bob).status_code == 404
        _login(client, "erin_dev")
    finally:
        client.__exit__(None, None, None)
